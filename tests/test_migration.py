"""Config entry migration (minor version) and repair issue cleanup."""

import ast
from pathlib import Path

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pvvx_ota import ISSUE_KEYS, async_migrate_entry
from custom_components.pvvx_ota.config_flow import PvvxOtaConfigFlow
from custom_components.pvvx_ota.const import CONF_HW_ID, CONF_VERSION, DOMAIN

from .fake_gatt import FakeClient
from .test_config import MAC, setup_cfg_entry

PKG = Path(__file__).parent.parent / "custom_components" / "pvvx_ota"
DATA = {CONF_ADDRESS: MAC, CONF_VERSION: 0x59, CONF_HW_ID: 10}


def make(hass: HomeAssistant, version: int, minor: int) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MAC, data=dict(DATA), options={"beta": True}, version=version, minor_version=minor
    )
    entry.add_to_hass(hass)
    return entry


def test_flow_declares_version_1_2():
    assert (PvvxOtaConfigFlow.VERSION, PvvxOtaConfigFlow.MINOR_VERSION) == (1, 2)


async def test_current_entry_is_unchanged(hass: HomeAssistant):
    entry = make(hass, 1, 2)
    assert await async_migrate_entry(hass, entry)
    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.data == DATA and entry.options == {"beta": True}


async def test_1_1_becomes_1_2_and_keeps_data(hass: HomeAssistant):
    entry = make(hass, 1, 1)
    assert await async_migrate_entry(hass, entry)
    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.data == DATA and entry.options == {"beta": True}


async def test_future_major_is_refused(hass: HomeAssistant):
    entry = make(hass, 2, 1)
    assert not await async_migrate_entry(hass, entry)
    assert (entry.version, entry.minor_version) == (2, 1)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_setup_of_a_current_entry_loads(hass: HomeAssistant, enable_bluetooth):
    entry, _calls, ctx = await setup_cfg_entry(hass, FakeClient())
    try:
        assert entry.state is ConfigEntryState.LOADED
    finally:
        [c.stop() for c in ctx]


def issue_keys_used() -> set[str]:
    keys: set[str] = set()
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) in ("_issue", "_clear_issue"):
                if node.args and isinstance(node.args[0], ast.Constant):
                    keys.add(node.args[0].value)
    return keys


def test_every_per_entry_issue_key_is_cleaned_up_on_removal():
    used = issue_keys_used()
    assert "tx_power_vbat_coin_cell" in used
    assert used <= set(ISSUE_KEYS), used - set(ISSUE_KEYS)


async def test_removing_the_entry_removes_every_issue(hass: HomeAssistant, enable_bluetooth):
    entry, _calls, ctx = await setup_cfg_entry(hass, FakeClient())
    try:
        for key in ISSUE_KEYS:
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{key}_{entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
            )
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        left = [i for (d, i) in ir.async_get(hass).issues if d == DOMAIN and i.endswith(entry.entry_id)]
        assert left == []
    finally:
        [c.stop() for c in ctx]
