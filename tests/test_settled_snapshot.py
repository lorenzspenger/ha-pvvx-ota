"""The settings snapshot is compared once after a flash or a reset, then settled: Restore and the settings repairs stay away."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import CONF_SNAPSHOT, DOMAIN
from custom_components.pvvx_ota.store import ConfigStore

from .fake_gatt import FakeClient
from .test_config import SAMPLE, fast_batch, issue, post_flash, setup_cfg_entry  # noqa: F401
from .test_repairs import UPDATE, crypto_client

DIFFERS = "settings_differ_after_flash"
RESET = "reset_defaults"


def change(client: FakeClient, **fields: int) -> None:
    client.cfg = client.cfg[:2] + cfg.apply(client.cfg, fields, 10, frozenset(fields))


async def after_flash_with_difference(hass, client):
    """A snapshot, a sensor whose interval differs, and the first comparison that follows the flash."""
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    store = entry.runtime_data
    store.take_snapshot()
    change(client, adv_interval=1)
    await store.async_refresh()
    store._update_settings_issue()  # what async_after_flash does
    return entry, store, ctx


async def test_a_new_snapshot_is_unsettled(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        assert store.settled  # no snapshot
        store.take_snapshot()
        assert not store.settled and store.snapshot["settled"] is False
    finally:
        [c.stop() for c in ctx]


async def test_matching_settings_at_the_first_comparison_settle_at_once(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, state, clients = await post_flash(hass, crypto_before=False, has_key=True, differ=False)
    store = entry.runtime_data
    assert store.settled and entry.data[CONF_SNAPSHOT]["settled"] is True and not store.can_restore
    assert issue(hass, entry, DIFFERS) is None


async def test_a_later_change_never_brings_restore_back_even_when_found_by_a_read(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, state, clients = await post_flash(hass, crypto_before=True, has_key=True, differ=False)
    store = entry.runtime_data
    assert store.settled
    raw = store.raw
    assert raw is not None
    for fields in ({"adv_interval": 1}, {"adv_crypto": 0}):  # another tool; set_encryption enable: false
        store.set_raw(raw[:2] + cfg.apply(raw, fields, 10, frozenset(fields)))
        assert not store.can_restore
        store._update_settings_issue()
        assert issue(hass, entry, DIFFERS) is None and issue(hass, entry, RESET) is None


async def test_a_difference_at_the_first_comparison_offers_restore_and_restoring_settles(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=SAMPLE)
    entry, store, ctx = await after_flash_with_difference(hass, client)
    try:
        assert store.can_restore and not store.settled and issue(hass, entry, DIFFERS)
        assert entry.data[CONF_SNAPSHOT]["compared"] is True
        await store.async_restore()
        assert cfg.get(client.cfg, "adv_interval") == 16
        assert store.settled and not store.can_restore and issue(hass, entry, DIFFERS) is None
        await store.async_request({"adv_interval": 3})  # a deliberate change afterwards
        await store.async_refresh()
        assert not store.can_restore and issue(hass, entry, DIFFERS) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_deliberate_set_encryption_after_settling_is_not_undone(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = crypto_client(True)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        store.take_snapshot()
        store._update_settings_issue()  # nothing differs: settled
        assert store.settled
        await hass.services.async_call(
            DOMAIN, "set_encryption", {"entity_id": UPDATE, "enable": False}, blocking=True, return_response=True
        )
        assert cfg.get(client.cfg, "adv_crypto") == 0 and not store.can_restore
    finally:
        [c.stop() for c in ctx]


async def test_a_difference_that_goes_away_again_settles(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, store, ctx = await after_flash_with_difference(hass, client)
    try:
        assert store.can_restore
        change(client, adv_interval=16)  # put back with another tool
        await store.async_refresh()
        assert store.settled and issue(hass, entry, DIFFERS) is None
    finally:
        [c.stop() for c in ctx]


async def test_ignoring_the_settings_repair_settles(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, store, ctx = await after_flash_with_difference(hass, client)
    try:
        assert store.can_restore
        ir.async_ignore_issue(hass, DOMAIN, f"{DIFFERS}_{entry.entry_id}", True)
        await hass.async_block_till_done()
        assert store.settled and not store.can_restore
        await store.async_refresh()
        store._update_settings_issue()
        assert issue(hass, entry, DIFFERS) is None
    finally:
        [c.stop() for c in ctx]


async def test_ignoring_the_reset_repair_settles(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        client.default_cfg = client.cfg[:2] + cfg.apply(
            client.cfg, {"adv_interval": 1}, 10, frozenset({"adv_interval"})
        )
        await store.async_reset_defaults()
        assert issue(hass, entry, RESET) and store.can_restore and not store.settled
        ir.async_ignore_issue(hass, DOMAIN, f"{RESET}_{entry.entry_id}", True)
        await hass.async_block_till_done()
        assert store.settled and not store.can_restore
    finally:
        [c.stop() for c in ctx]


async def test_a_reset_that_changes_nothing_settles(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        await store.async_reset_defaults()
        await store.async_reset_defaults()  # defaults reset again: nothing differs from the new snapshot
        assert store.settled and issue(hass, entry, RESET) is None
    finally:
        [c.stop() for c in ctx]


async def test_after_a_restart_settled_needs_no_read_and_unsettled_keeps_its_behaviour(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=SAMPLE)
    entry, store, ctx = await after_flash_with_difference(hass, client)
    try:
        fresh = ConfigStore(hass, entry)  # a new run: block not read
        assert fresh.raw is None and not fresh.settled and fresh.can_restore  # comparison still outstanding
        await store.async_restore()
        fresh = ConfigStore(hass, entry)
        assert fresh.raw is None and fresh.settled and not fresh.can_restore
    finally:
        [c.stop() for c in ctx]


async def test_an_old_snapshot_is_settled_unless_a_settings_repair_is_open(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        old = {"version": 0x59, "fields": {"adv_interval": 1}, "crypto": 0}

        def legacy() -> ConfigStore:
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_SNAPSHOT: dict(old)})
            return ConfigStore(hass, entry)

        assert legacy().settled and entry.data[CONF_SNAPSHOT]["settled"] is True
        store._issue(DIFFERS)
        migrated = legacy()
        assert not migrated.settled and migrated.can_restore
        store._clear_issue(DIFFERS)
        store._issue(RESET, fixable=True)
        assert not legacy().settled
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_over_an_unconfirmed_one_keeps_the_snapshot_unsettled(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        store.take_snapshot()
        store._update_settings_issue()
        assert store.settled
        snap = dict(store.snapshot)
        store.begin_flash(inherit=True)
        assert not store.settled and store.snapshot["fields"] == snap["fields"]
        assert store.snapshot["compared"] is False
        store.end_session()
    finally:
        [c.stop() for c in ctx]


async def test_a_reset_keeps_a_snapshot_that_is_not_settled_yet(hass: HomeAssistant, enable_bluetooth, fast_batch):
    """The snapshot of a flash that was not compared or restored yet holds the older settings: a reset must not replace it."""
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        store.take_snapshot()
        before = dict(store.snapshot["fields"])
        change(client, adv_interval=1)  # the settings now differ from the snapshot
        assert not store.settled
        await store.async_reset_defaults()
        assert store.snapshot["fields"] == before and not store.settled
    finally:
        [c.stop() for c in ctx]


async def test_diagnostics_list_the_flash_session_and_the_open_issue_ids(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics

    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        assert (await async_get_config_entry_diagnostics(hass, entry))["flash_session"] is None
        store.open_session(0x59, True)
        store._issue(RESET)
        dump = await async_get_config_entry_diagnostics(hass, entry)
        assert dump["flash_session"]["expected"] == 0x59 and dump["flash_session"]["unverified"] is True
        assert dump["open_issues"] == [RESET] and "last_clock" in dump
    finally:
        [c.stop() for c in ctx]
