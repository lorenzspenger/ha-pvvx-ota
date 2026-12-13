"""R3 (step write whose read-back fails), R6 (late batch after unload or removal), R7 (reload during a flash)."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from custom_components.pvvx_ota import clock as clk
from custom_components.pvvx_ota import drift as driftmod
from custom_components.pvvx_ota import get_shared
from custom_components.pvvx_ota import store as store_mod
from custom_components.pvvx_ota.ota import OtaError

from .test_config import SAMPLE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_store_behaviour import setup  # noqa: F401
from .translated import raises_key
from .waits import settle, wait_until

SET0 = 1_790_000_000


# -- R3 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fail_on", [1, 2])  # 1: the write itself, 2: the read-back
async def test_unconfirmed_step_write_counts_as_changed(fail_on, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    day2 = 2 * 86400
    now = datetime.fromtimestamp(SET0 + day2, UTC)
    reading = clk.DeviceTime(SET0 + day2 + 12, SET0)
    calls = []

    async def fake_send(client, payload, cmd, timeout):
        calls.append(payload)
        if payload[:1] == b"\x24" and len(payload) == 3:  # the write
            if fail_on == 1:
                raise OtaError("timeout")
            return payload
        if len(calls) > 2 and fail_on == 2:
            raise OtaError("timeout")  # the read-back
        return bytes([0x24]) + (16_000_000).to_bytes(4, "little")

    d = driftmod.ClockDrift()
    with (
        patch.object(driftmod, "send_command", fake_send),
        patch.object(driftmod.dt_util, "get_default_time_zone", return_value=UTC),
    ):
        changed = await d.check(object(), reading, now, "S")
    assert changed is True, d.last
    assert d.last["result"].startswith("write not confirmed")
    assert "not confirmed" in caplog.text


# -- R6 ----------------------------------------------------------------------------------------------


async def test_late_batch_after_unload_is_dropped(setup, caplog):  # noqa: F811
    import logging

    caplog.set_level(logging.DEBUG)
    hass, client, entry, store = setup
    writes = len(client.cfg_writes)
    task = asyncio.create_task(store.async_request({"screen_off": 1}))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(entry.entry_id)
    with raises_key("setting_not_written_unloaded"):  # the caller is told nothing was written
        await asyncio.wait_for(task, 5)
    assert len(client.cfg_writes) == writes
    assert "dropped" in caplog.text


async def test_late_batch_after_removal_creates_no_issue(setup):  # noqa: F811
    hass, client, entry, store = setup
    task = asyncio.create_task(store.async_request({"screen_off": 1}))
    await asyncio.sleep(0)
    await hass.config_entries.async_remove(entry.entry_id)
    with raises_key("setting_not_written_unloaded"):
        await asyncio.wait_for(task, 5)
    store._issue("pin_set")  # also directly: a removed entry gets none
    from homeassistant.helpers import issue_registry as ir

    assert ir.async_get(hass).async_get_issue("pvvx_ota", f"pin_set_{entry.entry_id}") is None
    store.set_raw(store.raw)  # no update of the removed entry


# -- R7 ----------------------------------------------------------------------------------------------


async def test_reload_waits_for_the_flash_to_end(setup, monkeypatch):  # noqa: F811
    hass, client, entry, store = setup
    monkeypatch.setattr(store_mod, "RELOAD_RECHECK", 0)  # look again on every loop turn
    reloads = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda eid: reloads.append(eid))
    shared = get_shared(hass)
    shared.flashing_address = store.address
    store.async_reload_when_idle(lambda: True)
    store.async_reload_when_idle(lambda: True)  # a second request does not start a second wait
    await settle()
    assert reloads == []
    shared.flashing_address = None
    store.session = object()  # the post-flash check is pending
    await settle()
    assert reloads == []
    store.session = None
    await wait_until(lambda: reloads)
    assert reloads == [entry.entry_id]


async def test_postponed_reload_is_skipped_when_no_longer_needed(setup, monkeypatch):  # noqa: F811
    hass, client, entry, store = setup
    monkeypatch.setattr(store_mod, "RELOAD_RECHECK", 0)  # look again on every loop turn
    reloads = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda eid: reloads.append(eid))
    store.session = object()
    store.async_reload_when_idle(lambda: False)
    store.session = None
    await wait_until(lambda: store._reload_wait.done())
    await settle()  # the wait looked again on every loop turn, finds the sensor idle and the reload not needed
    assert reloads == []


async def test_idle_sensor_reloads_at_once(setup, monkeypatch):  # noqa: F811
    hass, client, entry, store = setup
    reloads = []
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", lambda eid: reloads.append(eid))
    store.async_reload_when_idle(lambda: True)
    assert reloads == [entry.entry_id]


# -- the flush task of a cancelled caller ---------------------------------------------------------------


async def test_failed_write_of_a_cancelled_caller_leaves_no_unretrieved_exception(setup, monkeypatch):  # noqa: F811
    import gc

    from homeassistant.exceptions import HomeAssistantError

    hass, client, entry, store = setup
    gate = asyncio.Event()

    entered = asyncio.Event()

    async def failing_write(changes):
        entered.set()
        await gate.wait()
        raise HomeAssistantError("connection lost")

    monkeypatch.setattr(store, "_write", failing_write)
    reported = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: reported.append(ctx))
    caller = asyncio.create_task(store.async_request({"screen_off": 1}))
    await entered.wait()  # the batch is on its way
    caller.cancel()  # e.g. the service call timed out
    with pytest.raises(asyncio.CancelledError):
        await caller
    gate.set()
    await hass.async_block_till_done()
    flush, store._flush = store._flush, None
    assert flush is not None and flush.done()
    del flush
    gc.collect()  # asyncio reports an unretrieved exception when the task is garbage collected
    assert not [c for c in reported if "never retrieved" in c.get("message", "")]


# -- the text of a timeout names the command ------------------------------------------------------------


@pytest.mark.parametrize(
    ("expect", "text"),
    [(0x55, "version request"), (0x23, "clock request"), (0x24, "tick step request")],
)
async def test_timeout_text_names_the_command(expect, text):
    from custom_components.pvvx_ota import ota
    from custom_components.pvvx_ota.ota import NotPvvxError

    class Silent:
        async def start_notify(self, *_a):
            pass

        async def stop_notify(self, *_a):
            pass

        async def write_gatt_char(self, *_a, **_k):
            pass

    with pytest.raises(NotPvvxError, match=f"no answer to the {text}"):
        await ota.send_command(Silent(), bytes([expect]), expect, timeout=0.01)
