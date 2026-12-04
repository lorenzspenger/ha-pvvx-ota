"""Repair issue: a coin cell board reports a TX power in VBAT mode (rf_tx_power < 128)."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import DOMAIN

from .fake_gatt import FakeClient
from .test_config import SAMPLE, setup_cfg_entry

RF_INDEX = 8  # SAMPLE: rf_tx_power = 169 (+0.04 dBm, VANT)


def with_tx(raw: bytes, value: int) -> bytes:
    return raw[:RF_INDEX] + bytes([value]) + raw[RF_INDEX + 1 :]


def with_hw(raw: bytes, hw: int) -> bytes:
    return raw[:11] + bytes([hw]) + raw[12:]


def found(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"tx_power_vbat_coin_cell_{entry.entry_id}")


@pytest.mark.parametrize("hw", sorted(cfg.COIN_CELL_BY_HW))
def test_every_coin_cell_board_warns_in_vbat_mode_only(hw):
    assert cfg.vbat_on_coin_cell(with_tx(SAMPLE, 63), hw)  # +10.46 dBm
    assert cfg.vbat_on_coin_cell(with_tx(SAMPLE, 0), hw)  # lowest VBAT value
    assert not cfg.vbat_on_coin_cell(with_tx(SAMPLE, 191), hw)  # +3.01 dBm, VANT
    assert not cfg.vbat_on_coin_cell(with_tx(SAMPLE, 128), hw)  # first VANT value
    assert cfg.vbat_on_coin_cell(with_tx(SAMPLE, 127), hw)  # last VBAT value


@pytest.mark.parametrize("hw", [17, 6, 11, 13, 15, 99, None])
def test_other_and_unknown_boards_never_warn(hw):
    assert hw not in cfg.COIN_CELL_BY_HW
    assert not cfg.vbat_on_coin_cell(with_tx(SAMPLE, 63), hw)


def test_coin_cell_table_is_a_subset_of_known_boards():
    assert set(cfg.COIN_CELL_BY_HW) <= set(cfg.DISPLAY_BY_HW)
    assert not cfg.vbat_on_coin_cell(None, 10)
    assert not cfg.vbat_on_coin_cell(b"\x55\x20", 10)  # too short or unverified


async def test_read_raises_the_issue_and_a_later_vant_read_clears_it(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=with_tx(SAMPLE, 63))
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=10)
    try:
        issue = found(hass, entry)
        assert issue and not issue.is_fixable and issue.translation_key == "tx_power_vbat_coin_cell"
        entry.runtime_data.set_raw(with_tx(SAMPLE, 191))  # set to VANT, here or with another tool
        assert found(hass, entry) is None
        entry.runtime_data.set_raw(with_tx(SAMPLE, 41))  # set to VBAT outside Home Assistant
        assert found(hass, entry)
    finally:
        [c.stop() for c in ctx]


async def test_no_issue_for_a_vant_value_or_a_board_on_aaa_cells(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=10)
    try:
        assert found(hass, entry) is None
        entry.runtime_data.set_raw(with_hw(with_tx(SAMPLE, 63), 17))  # TS0201: 2xAAA
        assert found(hass, entry) is None
    finally:
        [c.stop() for c in ctx]
