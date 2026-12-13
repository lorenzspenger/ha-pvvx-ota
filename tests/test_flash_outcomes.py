"""``_async_flash`` outcome matrix: what the entity shows and which repair issue stands after each way a flash can end.

One table, one driver: the sensor answers (or does not) in the way that makes the outcome, the flash service runs, the
post-flash version check is run by the test (its timer is captured), and the same facts are read off every time: the
update entity's state, the repair issues, the entry's check marker, the flash record and the shared firmware lock.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import get_shared, ota
from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING, DOMAIN

from .fake_gatt import FakeClient
from .test_config import UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_lifecycle import ISSUE, UNCONFIRMED, flash
from .test_unsettled_flash import check_without_answer, same_side_sensor
from .test_verify_in_progress import attrs, entity_of
from .test_verify_resume import capture_timers
from .waits import wait_until


@dataclass
class Outcome:
    client: Callable[[], FakeClient]
    flash_error: str | None  # translation key of the error the service raises (None: it returns)
    check: str | None  # how the post-flash check runs: "reads" (the sensor answers) or "silent" (it never does)
    issue: str | None  # translation key of the flash_failed issue after everything ended
    unconfirmed: bool  # the "may not have been applied" issue stands
    version: str  # installed_version shown at the end
    record: str  # what the flash record's result starts with
    expect_check: bool = True  # the flash leaves a post-flash check behind


def old_firmware_stays():
    client = same_side_sensor()
    client.flash_to = 0x58  # the sensor reboots and still runs what it had
    return client


def silent_after_marker():
    client = same_side_sensor()
    client.after_marker = "stall"  # the end marker went out, then no answer and the link stays up
    return client


def link_dropped_mid_transfer():
    client = same_side_sensor()
    client.link_error_at = 6
    return client


def hanging_write():
    client = same_side_sensor()
    client.hang_write_at = 3  # one write never completes
    return client


OUTCOMES = {
    "success": Outcome(same_side_sensor, None, "reads", None, False, "5.9", "ok"),
    "sensor does not answer after the flash": Outcome(
        silent_after_marker, "flash_failed_unverified", "silent", "flash_failed_unverified", True, "5.8", "unverified"
    ),
    "version mismatch": Outcome(old_firmware_stays, None, "reads", "flash_failed_wrong_version", False, "5.8", "ok"),
    "link lost mid-transfer": Outcome(
        link_dropped_mid_transfer,
        "flash_failed_link_lost",
        None,
        "flash_failed_link_lost",
        False,
        "5.8",
        "failed",
        False,
    ),
    "timeout": Outcome(
        hanging_write, "flash_failed_timeout", None, "flash_failed_timeout", False, "5.8", "failed", False
    ),
}


def issue_keys(hass, entry):
    reg = ir.async_get(hass)
    flash_failed = reg.async_get_issue(DOMAIN, ISSUE)
    unconfirmed = reg.async_get_issue(DOMAIN, UNCONFIRMED.format(entry.entry_id))
    return (flash_failed.translation_key if flash_failed else None), unconfirmed is not None


def assert_idle(hass, entry):
    """Whatever the outcome: nothing is left running, locked or flagged as a flash in progress."""
    store = entry.runtime_data
    assert attrs(hass)["in_progress"] is False and attrs(hass)["update_percentage"] is None
    assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
    assert store.session is None and CONF_VERIFY_PENDING not in entry.data
    assert entity_of(hass)._verifying is False and not store.flashing


@pytest.mark.parametrize("case", OUTCOMES.values(), ids=OUTCOMES.keys())
async def test_flash_outcome(hass: HomeAssistant, enable_bluetooth, fast_batch, case: Outcome):
    client = case.client()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        real_flash = ota.flash

        async def quick_writes(*args, **kwargs):
            return await real_flash(*args, write_timeout=0.05, **kwargs)

        started, timer = capture_timers()
        with timer, patch("custom_components.pvvx_ota.update.flash", quick_writes):
            if case.flash_error is None:
                await flash(hass)
            else:
                with pytest.raises(HomeAssistantError) as info:
                    await flash(hass)
                assert info.value.translation_key == case.flash_error, (info.value.translation_key, str(info.value))
            await hass.async_block_till_done()
        assert len(started) == (1 if case.expect_check else 0)  # the version check is scheduled only after a transfer
        assert entry.runtime_data.last_flash["result"].startswith(case.record)
        if case.expect_check:
            assert attrs(hass)["in_progress"] is True  # until the check has ended
            assert client.marker_sent
            session = entry.runtime_data.session
            if case.check == "silent":
                await check_without_answer(entity_of(hass), session)
            else:
                started[0][1](None)
                await session.verify_task
            await hass.async_block_till_done()
        else:
            assert not client.marker_sent  # the old firmware is still on the sensor
        assert issue_keys(hass, entry) == (case.issue, case.unconfirmed)
        assert attrs(hass)["installed_version"] == case.version
        if case.unconfirmed:  # an answer that never came leaves the flash itself undecided
            assert not ir.async_get(hass).async_get_issue(DOMAIN, UNCONFIRMED.format(entry.entry_id)).is_fixable
        else:
            assert_idle(hass, entry)
        assert hass.states.get(UPDATE).state in ("on", "off")  # the entity is still there and answers
    finally:
        [c.stop() for c in ctx]


async def test_a_cancelled_flash_leaves_the_old_firmware_and_no_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = hanging_write()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        started, timer = capture_timers()
        with timer:
            install = hass.async_create_task(flash(hass))
            await wait_until(lambda: len(client.writes) == 3 and entry.runtime_data.session is not None)
            assert attrs(hass)["in_progress"] is True and get_shared(hass).lock.locked()
            install.cancel()
            await asyncio.gather(install, return_exceptions=True)
            await hass.async_block_till_done()
        assert install.cancelled() and not started and not client.marker_sent
        assert issue_keys(hass, entry) == (None, False)  # cancelled is not failed: nothing to repair
        assert (
            entry.runtime_data.last_flash["result"] == "failed before the transfer"
        )  # a plain cancel leaves the record as it started
        assert attrs(hass)["installed_version"] == "5.8"
        assert_idle(hass, entry)
        assert client.disconnected  # the link was dropped
    finally:
        [c.stop() for c in ctx]
