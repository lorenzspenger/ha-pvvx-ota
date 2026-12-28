"""Pairing a PIN sensor through a proxy that offers the pair_pvvx action: proxy lookup, flow PIN step, re-pair, redaction."""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.pvvx_ota import pairing
from custom_components.pvvx_ota.const import (
    CONF_BONDED_SCANNER,
    CONF_HW_ID,
    CONF_PIN,
    CONF_PIN_BONDED,
    CONF_VERSION,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    PAIRING_PACKAGE_VERSION,
)
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvvx_ota.ota import NotPvvxError, PairingRequiredError, ProbeLinkError

from .fake_gatt import FakeClient
from .test_config import MAC, SAMPLE, fast_batch, patch_catalog, setup_cfg_entry  # noqa: F401
from .test_ha import FLOW_CONN, fast_read_cfg, flow_conn, svc
from .test_pin_bond import PROXY, Linked, connects, probe  # noqa: F401
from .translated import raises_key
from .waits import settle, wait_until

SECRET_PIN = 424242


async def submit(hass, flow_id, pin):
    """Submit the PIN form and follow the progress step to the flow's next result."""
    r = await hass.config_entries.flow.async_configure(flow_id, {CONF_PIN: pin})
    while r["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        r = await hass.config_entries.flow.async_configure(flow_id)
    return r


def scanner_device(name, source, rssi):
    return SimpleNamespace(scanner=SimpleNamespace(name=name, source=source), advertisement=SimpleNamespace(rssi=rssi))


def offer(hass, node):
    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall):
        calls.append(call)

    hass.services.async_register("esphome", f"{node}_pair_pvvx", handler)
    return calls


async def test_proxies_offering_the_action_strongest_first(hass: HomeAssistant):
    offer(hass, "proxy_1")
    offer(hass, "proxy_2")
    devices = [
        scanner_device("proxy-2", "B", -81),
        scanner_device("proxy-1", PROXY, -64),
        scanner_device("proxy-3", "W", -50),  # strongest, but no action
        scanner_device("", "X", -40),  # nameless scanner
    ]
    with patch.object(pairing.bluetooth, "async_scanner_devices_by_address", return_value=devices):
        found = pairing.pairing_proxies(hass, MAC)
    assert [(p.name, p.source) for p in found] == [("proxy-1", PROXY), ("proxy-2", "B")]
    assert found[0].service == "proxy_1_pair_pvvx"
    with patch.object(pairing.bluetooth, "async_scanner_devices_by_address", side_effect=RuntimeError("no stack")):
        assert pairing.pairing_proxies(hass, MAC) == []


async def test_pair_calls_the_action_and_never_logs_the_pin(hass: HomeAssistant, caplog):
    caplog.set_level(logging.DEBUG)
    calls = offer(hass, "proxy_1")
    proxy = pairing.PairingProxy(PROXY, "proxy-1", "proxy_1_pair_pvvx")
    await pairing.async_pair(hass, proxy, MAC, SECRET_PIN, wait=0)
    assert len(calls) == 1 and calls[0].data == {"mac": MAC, "pin": SECRET_PIN}
    assert str(SECRET_PIN) not in caplog.text
    gone = pairing.PairingProxy(PROXY, "x", "no_such_pair_pvvx")
    try:
        await pairing.async_pair(hass, gone, MAC, SECRET_PIN, wait=0)
    except HomeAssistantError as err:
        assert str(SECRET_PIN) not in str(err)
    else:
        raise AssertionError("an unknown service must fail")


def connections(*clients):
    seq, kwargs = list(clients), []

    @asynccontextmanager
    async def fake(hass, address, name, **kw):
        kwargs.append(kw)
        client = seq.pop(0)
        try:
            yield client
        finally:
            await client.disconnect()

    return patch(FLOW_CONN, fake), kwargs


def refused():
    return Linked(needs_pairing=True, pair_helps=False)


PROXY_OFFER = pairing.PairingProxy(PROXY, "proxy-1", "proxy_1_pair_pvvx")


async def test_flow_asks_for_the_pin_pairs_and_stores_it(hass: HomeAssistant, enable_bluetooth, caplog):
    caplog.set_level(logging.DEBUG)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, kwargs = connections(refused(), Linked(cfg=SAMPLE))
    pair = AsyncMock()
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["type"] is FlowResultType.FORM and r["step_id"] == "pin"
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"][CONF_PIN] == SECRET_PIN and r["data"][CONF_PIN_BONDED] is True
    assert r["data"][CONF_BONDED_SCANNER] == PROXY
    pair.assert_awaited_once_with(hass, PROXY_OFFER, MAC, SECRET_PIN)
    assert kwargs[-1] == {"encrypt": True, "bonded_scanner": PROXY}
    assert str(SECRET_PIN) not in caplog.text


async def test_flow_wrong_pin_can_be_retried(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), refused(), Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], 111111)
        assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "pin_wrong"}
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY


async def test_flow_pin_step_errors_when_the_proxy_is_gone_or_unreachable(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused())
    offers = [[PROXY_OFFER], [], [PROXY_OFFER]]
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", side_effect=lambda *a: offers.pop(0)),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["step_id"] == "pin"
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "no_pairing_proxy"}
    # the pairing call itself fails
    with (
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(side_effect=HomeAssistantError("x"))),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["errors"] == {"base": "cannot_connect"}


def bonded_entry(hass, pin=SECRET_PIN):
    data = {CONF_ADDRESS: MAC, CONF_VERSION: 0x59, CONF_HW_ID: 10, CONF_PIN_BONDED: True, CONF_BONDED_SCANNER: PROXY}
    if pin is not None:
        data[CONF_PIN] = pin
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="ATC Kitchen top (00:00:01)",
        data=data,
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


async def setup_with(hass, entry, clients):
    seq = list(clients)

    @asynccontextmanager
    async def fake(hass_, address, name, **kw):
        yield seq.pop(0) if len(seq) > 1 else seq[0]

    p1, p2 = patch_catalog()
    ctx = (
        p1,
        p2,
        patch("custom_components.pvvx_ota.update.async_connected", fake),
        patch("custom_components.pvvx_ota.store.async_connected", fake),
    )
    for c in ctx:
        c.start()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await entry.runtime_data.first_read
    await hass.async_block_till_done()
    return ctx


async def test_diagnostics_redact_the_stored_pin(hass: HomeAssistant, enable_bluetooth):
    entry = bonded_entry(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"][CONF_PIN] == "**REDACTED**"
    assert str(SECRET_PIN) not in str(diag)


async def test_diagnostics_hide_addresses_and_proxy_names_consistently(hass: HomeAssistant, enable_bluetooth):
    import json
    import re

    from custom_components.pvvx_ota.shared import get_shared

    entry = bonded_entry(hass)
    hass.config_entries.async_update_entry(entry, title="ATC Kitchen top (00:00:01)")
    other = "11:22:33:44:55:66"
    shared = get_shared(hass)
    shared.links[MAC] = f"kitchen-proxy ({PROXY}), RSSI -60"
    store = SimpleNamespace(
        raw=None,
        hw_id=None,
        capabilities=set(),
        last_clock=None,
        last_clock_read=None,
        session=None,
        drift=SimpleNamespace(last=None),
        last_flash={"link": f"kitchen-proxy ({PROXY.lower()}), RSSI -61", "other": f"bedroom ({other}), RSSI -70"},
        snapshot=None,
    )
    entry.runtime_data = store
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, MAC)},
        name=f"bedroom ({MAC})",
    )
    dr.async_get(hass).async_update_device(dev.id, name_by_user="Kitchen shelf")
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "x",
        config_entry=entry,
        device_id=dev.id,
        suggested_object_id="kitchen_top",
        translation_key="adv_type",
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag, default=str)
    assert not re.search(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", text, re.IGNORECASE)
    for hidden in ("kitchen", "Kitchen", "shelf", "top", "bedroom", str(SECRET_PIN), MAC, PROXY):
        assert hidden not in text
    assert diag["entry"]["title"] == "sensor (00:00:01)"
    assert diag["devices"][0]["name"] == "device_1"
    assert diag["entities"] == ["sensor.adv_type"]
    assert diag["entry"]["data"][CONF_ADDRESS] == "XX:XX:XX:" + MAC[9:]
    assert diag["entry"]["data"][CONF_BONDED_SCANNER] == "XX:XX:XX:" + PROXY[9:]
    # the same proxy is the same pseudonym everywhere, another proxy another one
    assert diag["last_connection_via"] == f"proxy_1 (XX:XX:XX:{PROXY[9:]}), RSSI -60"
    assert diag["last_flash"]["link"] == f"proxy_1 (XX:XX:XX:{PROXY[9:]}), RSSI -61"
    assert diag["last_flash"]["other"].startswith("proxy_2 (XX:XX:XX:44:55:66)")
    assert diag["devices"][0]["connections"] == [[dr.CONNECTION_BLUETOOTH, "XX:XX:XX:" + MAC[9:]]]


async def test_diagnostics_hide_names_in_last_flash_error_texts(hass: HomeAssistant, enable_bluetooth):
    import json
    import re

    from custom_components.pvvx_ota.device import SilentLinkError
    from custom_components.pvvx_ota.ota import PairingRequiredError

    title = "ATC Kitchen top (00:00:01)"
    entry = bonded_entry(hass)
    hass.config_entries.async_update_entry(entry, title=title)
    node = "kitchen-proxy"
    scanner = SimpleNamespace(name=f"{node} ({PROXY})", source=PROXY)
    weak = f"weak signal: -92 dBm via {node}, a flash through this link may be slow or fail"
    pairing = PairingRequiredError(f"{title}: the bond with the paired proxy does not work any more: {title}")
    silent = SilentLinkError(f"{title}: no reply on the encrypted link (the bond is not accepted)")
    entry.runtime_data = SimpleNamespace(
        raw=None,
        hw_id=None,
        capabilities=set(),
        last_clock=None,
        last_clock_read=None,
        session=None,
        drift=SimpleNamespace(last=None),
        last_flash={
            "result": f"failed: {pairing} ({weak})",
            "again": f"failed: {silent}",
            "mixed": f"{title.upper()} via {node.upper()} {MAC}",
        },
        snapshot=None,
    )
    with patch("custom_components.pvvx_ota.diagnostics.bluetooth.async_current_scanners", return_value=[scanner]):
        diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag, default=str)
    assert not re.search(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", text, re.IGNORECASE)
    for hidden in ("kitchen", "Kitchen", "KITCHEN", "ATC Kitchen", MAC, PROXY):
        assert hidden not in text
    assert "proxy_1" in diag["last_flash"]["result"]
    assert diag["last_flash"]["again"].startswith("failed: sensor (00:00:01): no reply")


def test_diagnostics_link_forms():
    from custom_components.pvvx_ota.diagnostics import _Pseudonyms

    p = _Pseudonyms()
    assert p.link("AA:BB:CC:00:00:01, RSSI unknown") == "proxy_1 (XX:XX:XX:00:00:01), RSSI unknown"
    assert p.link("hci0, RSSI -5") == "proxy_2, RSSI -5"
    assert p.link("hci0, RSSI -9") == "proxy_2, RSSI -9"
    assert p.link("an unknown proxy (no scanner)") == "an unknown proxy (no scanner)"
    assert p.named("kitchen (AA:BB:CC:00:00:01) x") == "proxy_1 (XX:XX:XX:00:00:01) x"
    assert p.mac("aa-bb-cc-dd-ee-ff") == "XX:XX:XX:DD:EE:FF"


def test_diagnostics_names_are_replaced_as_whole_words_only():
    from custom_components.pvvx_ota.diagnostics import _Pseudonyms

    p = _Pseudonyms({"Bad": "area", "ATC Bad": "sensor"})
    assert p.known("ATC Bad: bad key, badge, Bad.") == "sensor: area key, badge, area."


async def test_flow_without_a_pairing_proxy_treats_a_silent_sensor_after_pair_as_no_bond(
    hass: HomeAssistant, enable_bluetooth
):
    """Bond probing (hand-written ble_client route): without a bond pair() stalls and the sensor stays silent
    (NotPvvxError): that is "no bond" (ignored, pin_protected), not a "not pvvx" abort."""
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), Linked(no_reply=True))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[]),
        patch("custom_components.pvvx_ota.ota.CFG_TIMEOUT", 0.05),
        patch("custom_components.pvvx_ota.config_flow.read_cfg", fast_read_cfg),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "pin_protected"


async def test_flow_with_a_pairing_proxy_goes_straight_to_the_pin_step(hass: HomeAssistant, enable_bluetooth):
    """No bond probing when a proxy can pair: a probe on a bond-less proxy leaves its security manager busy."""
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, kwargs = connections(refused())  # a second connection would run out of clients
    with ctx, patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "pin" and kwargs == [{}]


def test_node_name_drops_the_mac_habluetooth_appends():
    assert pairing.node_name("proxy-3 (AA:BB:CC:00:00:03)") == "proxy-3"
    assert pairing.node_name("proxy-3") == "proxy-3"
    assert pairing.node_name("proxy (not a mac)") == "proxy (not a mac)"


async def test_proxies_are_found_by_their_real_scanner_names(hass: HomeAssistant):
    """habluetooth names an ESPHome proxy '<node> (<MAC>)': the service belongs to the node alone."""
    offer(hass, "proxy_3")
    devices = [scanner_device("proxy-3 (AA:BB:CC:00:00:03)", "AA:BB:CC:00:00:03", -78)]
    with patch.object(pairing.bluetooth, "async_scanner_devices_by_address", return_value=devices):
        found = pairing.pairing_proxies(hass, MAC)
    assert [(p.name, p.source, p.service) for p in found] == [("proxy-3", "AA:BB:CC:00:00:03", "proxy_3_pair_pvvx")]


# -- reauthentication and reconfiguration ----------------------------------------------------------------------


def pin_entry(hass, pin=None, bonded=True):
    data = {CONF_ADDRESS: MAC, CONF_VERSION: 0x59, CONF_HW_ID: 10}
    if bonded:
        data |= {CONF_PIN_BONDED: True, CONF_BONDED_SCANNER: "OLD:PROXY"}
    if pin is not None:
        data[CONF_PIN] = pin
    # newer Home Assistant aborts a flow on an entry that is not at the handler's version (one that was never set up and so
    # never migrated): a real entry is, so the test entry has to be too
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="ATC Sensor 3",
        data=data,
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


async def test_reauth_asks_for_the_pin_pairs_and_updates_the_entry(hass: HomeAssistant, enable_bluetooth, caplog):
    caplog.set_level(logging.DEBUG)
    entry = pin_entry(hass)
    r = await entry.start_reauth_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reauth_confirm"
    assert r["description_placeholders"]["name"] == "ATC Sensor 3"
    ctx, kwargs = connections(Linked(cfg=SAMPLE))
    pair = AsyncMock()
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reauth_successful"
    assert entry.data[CONF_PIN] == SECRET_PIN and entry.data[CONF_BONDED_SCANNER] == PROXY
    assert entry.data[CONF_PIN_BONDED] is True
    pair.assert_awaited_once_with(hass, PROXY_OFFER, MAC, SECRET_PIN)
    assert kwargs == [{"encrypt": True, "bonded_scanner": PROXY}]
    assert str(SECRET_PIN) not in caplog.text


async def test_reauth_wrong_pin_or_no_pairing_proxy_shows_errors_and_can_retry(hass: HomeAssistant, enable_bluetooth):
    entry = pin_entry(hass)
    r = await entry.start_reauth_flow(hass)
    with patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[]):
        r = await submit(hass, r["flow_id"], 111111)
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "no_pairing_proxy"}
    ctx, _ = connections(refused(), Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await submit(hass, r["flow_id"], 111111)
        assert r["errors"] == {"base": "pin_wrong"}  # the sensor still refuses
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and entry.data[CONF_PIN] == SECRET_PIN


async def test_reauth_not_pvvx_after_pairing_aborts(hass: HomeAssistant, enable_bluetooth):
    entry = pin_entry(hass)
    r = await entry.start_reauth_flow(hass)
    with (
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.config_flow.read_cfg", AsyncMock(return_value=(None, None))),
        patch(FLOW_CONN, connections(Linked(cfg=SAMPLE))[0].new),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "not_pvvx"


async def test_reconfigure_stores_the_pin_of_a_bonded_sensor(hass: HomeAssistant, enable_bluetooth):
    entry = pin_entry(hass)
    r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reconfigure"
    ctx, _ = connections(Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PIN] == SECRET_PIN


async def test_reconfigure_with_an_update_listener_reloads_without_the_ha_warning(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    """The update entity adds an entry update listener; the flow must not use the HA helper that reports it."""
    entry = pin_entry(hass)
    entry.add_update_listener(AsyncMock())
    r = await entry.start_reconfigure_flow(hass)
    ctx, _ = connections(Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PIN] == SECRET_PIN and entry.data[CONF_ADDRESS] == MAC
    reload.assert_called_once_with(entry.entry_id)
    assert "update listener" not in caplog.text


async def test_reconfigure_pairs_a_sensor_that_got_its_pin_after_it_was_added(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    caplog.set_level(logging.DEBUG)
    entry = pin_entry(hass, bonded=False)
    issue_ids = [f"pin_set_{entry.entry_id}", f"pin_bond_lost_{entry.entry_id}", f"pin_proxy_missing_{entry.entry_id}"]
    for issue_id in issue_ids:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=issue_id[:-33]
        )
    with patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[]):
        r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "no_pairing_proxy"
    assert CONF_PIN_BONDED not in entry.data
    with patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]):
        r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reconfigure"
    ctx, kwargs = connections(Linked(cfg=SAMPLE))
    pair = AsyncMock()
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PIN] == SECRET_PIN and entry.data[CONF_PIN_BONDED] is True
    assert entry.data[CONF_BONDED_SCANNER] == PROXY
    pair.assert_awaited_once_with(hass, PROXY_OFFER, MAC, SECRET_PIN)
    assert kwargs == [{"encrypt": True, "bonded_scanner": PROXY}]
    assert all(ir.async_get(hass).async_get_issue(DOMAIN, i) is None for i in issue_ids)
    assert str(SECRET_PIN) not in caplog.text


async def test_reconfigure_on_a_sensor_without_a_pin_aborts_and_pairs_nothing(hass: HomeAssistant, enable_bluetooth):
    entry = pin_entry(hass, bonded=False)
    ctx, kwargs = connections(Linked(cfg=SAMPLE))
    pair = AsyncMock()
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
    ):
        r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "no_pin"
    assert kwargs == [{}]  # one plain read, no encrypted link
    pair.assert_not_awaited()
    assert CONF_PIN not in entry.data and CONF_PIN_BONDED not in entry.data


async def test_reconfigure_pairs_when_the_sensor_refuses_a_plain_read_without_an_issue(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    """A PIN set after the last read: no issue yet, but the sensor refuses the plain read, so the dialog goes on."""
    caplog.set_level(logging.DEBUG)
    entry = pin_entry(hass, bonded=False)
    ctx, kwargs = connections(refused(), Linked(cfg=SAMPLE))
    with ctx, patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]):
        r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reconfigure"
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PIN] == SECRET_PIN and entry.data[CONF_PIN_BONDED] is True
    assert kwargs[0] == {} and kwargs[1] == {"encrypt": True, "bonded_scanner": PROXY}
    assert str(SECRET_PIN) not in caplog.text


async def test_reconfigure_with_the_pin_set_issue_open_does_not_probe_the_sensor(hass: HomeAssistant, enable_bluetooth):
    entry = pin_entry(hass, bonded=False)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"pin_set_{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="pin_set",
    )
    ctx, kwargs = connections()
    with ctx, patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]):
        r = await entry.start_reconfigure_flow(hass)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reconfigure"
    assert kwargs == []


async def test_dead_bond_without_a_pin_starts_reauth_but_unreachable_does_not(
    hass: HomeAssistant, connects, monkeypatch
):
    from custom_components.pvvx_ota import device as dev

    monkeypatch.setattr(dev, "PROBE_TIMEOUT", 0.05)
    monkeypatch.setattr("custom_components.pvvx_ota.ota.CFG_TIMEOUT", 0.05)
    entry = pin_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_BONDED_SCANNER: PROXY})
    started = []
    monkeypatch.setattr(type(entry), "async_start_reauth", lambda self, hass_, *a, **k: started.append(self.entry_id))
    # unreachable: the paired proxy does not hear the sensor, no connection, no reauth
    connects.devices.clear()
    with raises_key("paired_proxy_does_not_see_sensor"):
        async with dev.async_connected(hass, MAC, "ATC"):
            pass
    assert started == []
    # a dead bond (the sensor refuses after the encrypt step) and no PIN: reauth
    connects.devices[:] = [
        SimpleNamespace(
            scanner=SimpleNamespace(source=PROXY, name="p"),
            advertisement=SimpleNamespace(rssi=-50),
            ble_device=object(),
        )
    ]
    connects.append(refused())
    with pytest.raises(PairingRequiredError):
        async with dev.async_connected(hass, MAC, "ATC"):
            pass
    assert started == [entry.entry_id]
    # with a stored PIN and a successful re-pair: no reauth
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PIN: SECRET_PIN})
    monkeypatch.setattr(dev, "async_repair", AsyncMock(return_value=True))
    connects.extend([refused(), Linked(cfg=SAMPLE)])
    async with dev.async_connected(hass, MAC, "ATC"):
        pass
    assert started == [entry.entry_id]
    # the config flow's own verification (explicit encrypt) never starts a reauth
    hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != CONF_PIN})
    connects.append(refused())
    with pytest.raises(PairingRequiredError):
        async with dev.async_connected(hass, MAC, "ATC", encrypt=True, bonded_scanner=PROXY):
            pass
    assert started == [entry.entry_id]


# -- waiting for the proxy's pairer to be done ---------------------------------------------------------------

NODE = "proxy-1"


def esphome_node(hass, node=NODE):
    entry = MockConfigEntry(domain="esphome", title=node, data={"device_name": node})
    entry.add_to_hass(hass)
    return entry


def node_entity(hass, entry, domain, name, uid):
    return (
        er.async_get(hass).async_get_or_create(domain, "esphome", uid, config_entry=entry, original_name=name).entity_id
    )


def proxy_with_busy_entity(hass, node=NODE, name="pvvx pairer busy"):
    return node_entity(hass, esphome_node(hass, node), "binary_sensor", name, f"{node}-busy")


async def test_busy_and_result_entities_are_found_through_the_nodes_config_entry(hass: HomeAssistant):
    assert pairing.busy_entity(hass, NODE) is None  # no such node
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    result = node_entity(hass, entry, "sensor", "pvvx pair result", "result")
    node_entity(hass, entry, "binary_sensor", "Fan", "fan")
    assert pairing.busy_entity(hass, NODE) == busy and pairing.result_entity(hass, NODE) == result
    assert pairing.busy_entity(hass, "proxy_1") == busy  # slug-equal names match
    assert pairing.busy_entity(hass, "proxy-2") is None
    other = esphome_node(hass, "proxy-2")
    node_entity(hass, other, "binary_sensor", "Fan", "fan2")
    assert pairing.busy_entity(hass, "proxy-2") is None  # a node whose package has no such entity


async def test_a_user_renamed_entity_is_still_found(hass: HomeAssistant):
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    er.async_get(hass).async_update_entity(busy, name="Pairer is busy")
    assert pairing.busy_entity(hass, NODE) == busy
    other = node_entity(hass, entry, "binary_sensor", "Fan", "fan")
    er.async_get(hass).async_update_entity(other, name="pvvx pairer busy")  # a user name alone never matches
    assert pairing.busy_entity(hass, NODE) == busy


def package_issue(hass, node=NODE):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"pairing_package_outdated_{node.replace('-', '_')}")


async def test_outdated_or_missing_package_version_raises_one_warning_and_a_repair_issue(hass: HomeAssistant, caplog):
    entry = esphome_node(hass)  # no version entity: an older package
    pairing.check_package_version(hass, NODE)
    pairing.check_package_version(hass, NODE)
    assert caplog.text.count("older than this integration expects") == 1
    issue = package_issue(hass)
    assert issue is not None and issue.translation_placeholders == {"proxy": NODE} and issue.is_persistent
    version = node_entity(hass, entry, "sensor", "pvvx package version", "version")
    er.async_get(hass).async_update_entity(version, name="Package")  # renamed by the user: still found
    hass.states.async_set(version, "unavailable")  # proxy offline: no verdict
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is not None
    hass.states.async_set(version, "1")
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is not None
    hass.states.async_set(version, "garbage")
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is not None
    hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION))
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is None  # a later pairing with the current package clears it
    hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION + 1))
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is None


@pytest.mark.parametrize(
    ("state", "outdated"),
    [
        (f"{PAIRING_PACKAGE_VERSION}", False),
        (f"{PAIRING_PACKAGE_VERSION}.0", False),
        (f"{PAIRING_PACKAGE_VERSION}.1", False),
        (f"{PAIRING_PACKAGE_VERSION}.12", False),
        (f" {PAIRING_PACKAGE_VERSION}.1 ", False),
        (f"{PAIRING_PACKAGE_VERSION + 1}.0", False),
        (f"{PAIRING_PACKAGE_VERSION - 1}.9", True),  # the minor part never makes up for an older major
        (f"{PAIRING_PACKAGE_VERSION - 1}.0", True),
        ("0.5", True),
        ("3.", True),
        (".5", True),
        ("3.1.2", True),
        ("v3", True),
        ("-3", True),
        ("garbage", True),
    ],
)
async def test_the_package_version_may_be_dotted_and_only_its_major_part_counts(hass: HomeAssistant, state, outdated):
    entry = esphome_node(hass)
    version = node_entity(hass, entry, "sensor", "pvvx package version", "version")
    hass.states.async_set(version, state)
    pairing.check_package_version(hass, NODE)
    assert (package_issue(hass) is not None) is outdated


async def test_a_dotted_version_clears_an_existing_repair_issue(hass: HomeAssistant):
    entry = esphome_node(hass)
    version = node_entity(hass, entry, "sensor", "pvvx package version", "version")
    hass.states.async_set(version, "1")
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is not None
    hass.states.async_set(version, f"{PAIRING_PACKAGE_VERSION}.1")
    pairing.check_package_version(hass, NODE)
    assert package_issue(hass) is None


async def test_pair_checks_the_package_version(hass: HomeAssistant, monkeypatch):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    entity_id = proxy_with_busy_entity(hass)
    hass.states.async_set(entity_id, "off")
    offer(hass, "proxy_1")
    await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert package_issue(hass) is not None  # the proxy has no version entity


async def test_pair_waits_for_the_pairer_to_go_idle(hass: HomeAssistant, monkeypatch):

    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0)  # no timer in the way: only the busy entity can hold it back
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0)
    entity_id = proxy_with_busy_entity(hass)
    hass.states.async_set(entity_id, "off")
    calls = offer(hass, "proxy_1")
    hass.states.async_set(entity_id, "on")  # the pairer is busy until the test says it is done
    pair = hass.async_create_task(pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0))
    await settle()
    assert not pair.done() and len(calls) == 1  # it has called the proxy and waits for the pairer
    hass.states.async_set(entity_id, "off")  # the pairer is done: only now may it return
    await pair


async def test_pair_gives_up_waiting_for_a_stuck_pairer_and_falls_back_without_the_entity(
    hass: HomeAssistant, monkeypatch, caplog
):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    monkeypatch.setattr(pairing, "PAIR_BUSY_TIMEOUT", 0.1)
    entity_id = proxy_with_busy_entity(hass)
    hass.states.async_set(entity_id, "on")  # never goes off
    offer(hass, "proxy_1")
    await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert "still busy" in caplog.text
    # an older package without the entity: the fixed wait
    caplog.clear()
    older = pairing.PairingProxy("11:22:33:44:55:66", "old", "old_pair_pvvx")
    offer(hass, "old")
    await pairing.async_pair(hass, older, MAC, SECRET_PIN, wait=0)
    assert "no pairer-busy entity" in caplog.text


async def test_pairer_that_never_reached_the_sensor_is_retried_then_reported(hass: HomeAssistant, monkeypatch):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    result = node_entity(hass, entry, "sensor", "pvvx pair result", "result")
    hass.states.async_set(busy, "off")
    calls = offer(hass, "proxy_1")
    hass.states.async_set(result, "no connection")
    with raises_key("pair_connect_failed", pairing.PairConnectError):
        await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert len(calls) == 2  # tried twice
    # the second attempt reaches the sensor
    calls.clear()
    states = iter(["no connection", "connected"])

    async def handler(call):
        calls.append(call)
        hass.states.async_set(result, next(states))

    hass.services.async_register("esphome", "proxy_1_pair_pvvx", handler)
    await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert len(calls) == 2


async def test_a_timeout_result_is_retried_like_no_connection(hass: HomeAssistant, monkeypatch):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    result = node_entity(hass, entry, "sensor", "pvvx pair result", "result")
    hass.states.async_set(busy, "off")
    calls = offer(hass, "proxy_1")
    hass.states.async_set(result, "timeout")
    with raises_key("pair_connect_failed", pairing.PairConnectError):
        await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert len(calls) == 2


async def test_flow_reports_a_pairer_that_could_not_connect(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch(
            "custom_components.pvvx_ota.config_flow.async_pair",
            AsyncMock(side_effect=pairing.PairConnectError("proxy-1", MAC)),
        ),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "pair_connect_failed"}


def test_link_check_waits_as_long_as_a_normal_config_read():
    """A sensor with a slow connection interval needs about 2 s per GATT operation: 4 s misjudged a healthy link."""
    from custom_components.pvvx_ota import device as dev
    from custom_components.pvvx_ota.ota import CFG_TIMEOUT

    assert dev.PROBE_TIMEOUT >= CFG_TIMEOUT


async def test_pairing_without_a_passkey_prompt_is_named_in_the_flow(hass: HomeAssistant, enable_bluetooth):
    """The proxy paired but the sensor never asked for the PIN (Just Works) and then refuses the key: not a wrong PIN."""
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), refused(), Linked(cfg=SAMPLE))
    results = iter(["no passkey asked", "passkey answered"])
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(side_effect=lambda *a: next(results))),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "pair_no_passkey"}
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY


async def test_pair_returns_what_the_proxy_reports(hass: HomeAssistant, monkeypatch):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    result = node_entity(hass, entry, "sensor", "pvvx pair result", "result")
    hass.states.async_set(busy, "off")
    offer(hass, "proxy_1")
    assert await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0) is None  # no result reported yet
    hass.states.async_set(result, "no passkey asked")
    assert await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0) == "no passkey asked"
    older = pairing.PairingProxy("11:22:33:44:55:66", "old", "old_pair_pvvx")
    offer(hass, "old")
    assert await pairing.async_pair(hass, older, MAC, SECRET_PIN, wait=0) is None  # an older package: unknown


# -- firmware info in the failure message, and the repair issue a failed pairing leaves ---------------------------


async def test_second_failed_pairing_leaves_a_repair_issue_that_goes_when_the_sensor_is_added(
    hass: HomeAssistant, enable_bluetooth
):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    bad = lambda: Linked(needs_pairing=True, pair_helps=False)  # noqa: E731
    ctx, _ = connections(refused(), bad(), bad(), Linked(cfg=SAMPLE))
    issues = ir.async_get(hass)
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(return_value="passkey answered")),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], 111111)
        assert r["errors"] == {"base": "pin_wrong"}
        assert issues.async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}") is None  # one failure: only the form's error
        r = await submit(hass, r["flow_id"], 111111)
        issue = issues.async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}")  # the second one leaves a trace
        assert issue is not None and (
            issue.translation_placeholders["name"],
            issue.translation_placeholders["address"],
        ) == ("ATC_000001 (00:00:01)", MAC)
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert issues.async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}") is None  # gone once the sensor is added


# -- a sensor that still refuses after a correct pairing is not retried through other proxies ---------------


def proxies(n):
    return [pairing.PairingProxy(f"AA:00:00:00:00:0{i}", f"proxy-{i}", f"proxy_{i}_pair_pvvx") for i in range(n)]


async def test_only_the_best_proxy_pairs_and_a_refusing_sensor_gets_the_checklist(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    caplog.set_level(logging.DEBUG)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    first, second = proxies(2)
    ctx, kwargs = connections(refused(), refused(), Linked(cfg=SAMPLE))
    pair = AsyncMock(return_value="passkey answered")
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[first, second]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "pin_wrong"}
    assert [c.args[1] for c in pair.await_args_list] == [first]  # the second proxy is never asked
    assert kwargs[1:] == [{"encrypt": True, "bonded_scanner": first.source}]
    assert "pairing through proxy-0 finished but the sensor still refuses" in caplog.text
    assert str(SECRET_PIN) not in caplog.text


async def test_a_refusing_sensor_twice_leaves_the_repair_issue(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), refused(), refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=proxies(3)),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(return_value="no passkey asked")),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "pair_no_passkey"}
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}") is None
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "pair_no_passkey"}
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, f"pin_pairing_failed_{MAC}"
    )  # the second failed attempt leaves it


async def test_a_pairer_that_cannot_connect_or_a_service_error_ends_the_attempt_with_its_own_error(
    hass: HomeAssistant, enable_bluetooth
):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused())
    errors = iter([pairing.PairConnectError("proxy-1", MAC), HomeAssistantError("service gone")])

    async def pair(*args):
        raise next(errors)

    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=proxies(2)),
        patch("custom_components.pvvx_ota.config_flow.async_pair", pair),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "pair_connect_failed"}
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "cannot_connect"}


async def test_the_progress_step_shows_while_the_pairing_runs(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    release = asyncio.Event()

    async def slow_pair(*args):
        await release.wait()
        return "passkey answered"

    ctx, _ = connections(refused(), Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=proxies(1)),
        patch("custom_components.pvvx_ota.config_flow.async_pair", slow_pair),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_PIN: SECRET_PIN})
        assert r["type"] is FlowResultType.SHOW_PROGRESS and r["progress_action"] == "pairing"
        r = await hass.config_entries.flow.async_configure(r["flow_id"])  # asked again while it still runs
        assert r["type"] is FlowResultType.SHOW_PROGRESS
        release.set()
        await hass.async_block_till_done()
        r = await hass.config_entries.flow.async_configure(r["flow_id"])
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY


# -- hassfest: no URLs in the strings, so the flasher link comes in as a placeholder --------------------------


def test_the_strings_carry_no_urls_and_the_flasher_link_is_a_placeholder():
    import json
    import re
    from pathlib import Path

    from custom_components.pvvx_ota.const import FLASHER_URL

    base = Path(__file__).parent.parent / "custom_components" / "pvvx_ota"
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        text = (base / name).read_text(encoding="utf-8")
        assert not re.search(r"https?://", text), f"{name} contains a URL"
        data = json.loads(text)
        for where in (data["config"]["error"]["pin_wrong"], data["config"]["error"]["pair_no_passkey"]):
            assert "{flasher_url}" in where and "{name}" in where
        assert "{flasher_url}" in data["issues"]["pin_pairing_failed"]["description"]
    assert FLASHER_URL.startswith("https://") and FLASHER_URL.endswith("TelinkMiFlasher.html")


async def test_the_flasher_link_reaches_the_form_and_the_repair_issue(hass: HomeAssistant, enable_bluetooth):
    from custom_components.pvvx_ota.const import FLASHER_URL

    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), refused(), refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(return_value="passkey answered")),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["description_placeholders"]["flasher_url"] == FLASHER_URL  # the first form
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        assert r["errors"] == {"base": "pin_wrong"} and r["description_placeholders"]["flasher_url"] == FLASHER_URL
        await submit(hass, r["flow_id"], SECRET_PIN)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}")
    assert issue is not None and issue.translation_placeholders["flasher_url"] == FLASHER_URL


# -- forgetting the bond when the entry is removed ----------------------------------------------------------


def bonded_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="ATC_000001",
        data={
            CONF_ADDRESS: MAC,
            CONF_VERSION: 0x59,
            CONF_HW_ID: 10,
            CONF_PIN_BONDED: True,
            CONF_BONDED_SCANNER: PROXY,
            CONF_PIN: SECRET_PIN,
        },
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


async def test_removing_a_bonded_entry_asks_its_proxy_to_forget_the_bond(hass: HomeAssistant):
    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall):
        calls.append(call)

    hass.services.async_register("esphome", "proxy_1_forget_pvvx", handler)
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await hass.config_entries.async_remove(entry.entry_id)
    assert [dict(c.data) for c in calls] == [{"mac": MAC}]  # the MAC only: never the PIN


async def test_an_older_package_without_the_action_leaves_the_bond_and_says_so(hass: HomeAssistant, caplog):
    caplog.set_level(logging.INFO)
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1", source=PROXY)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await hass.config_entries.async_remove(entry.entry_id)  # removal itself never fails
    assert "bond" in caplog.text and "stays on it" in caplog.text
    assert str(SECRET_PIN) not in caplog.text


def forget_proxy(hass, busy_state):
    """A bonded proxy with the forget action; busy_state None = its package has no pairer-busy entity."""
    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall):
        calls.append(call)

    hass.services.async_register("esphome", "proxy_1_forget_pvvx", handler)
    if busy_state is not None:
        entity_id = proxy_with_busy_entity(hass)
        hass.states.async_set(entity_id, busy_state)
    else:
        entity_id = None
    return calls, entity_id, SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)


async def test_forget_waits_for_a_busy_pairer_then_calls(hass: HomeAssistant):
    calls, busy, scanner = forget_proxy(hass, "on")

    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        forget = hass.async_create_task(pairing.async_forget_bond(hass, MAC, PROXY))
        await settle()
        assert not forget.done() and not calls  # not called while busy
        hass.states.async_set(busy, "off")
        assert await forget is True
    assert [dict(c.data) for c in calls] == [{"mac": MAC}]


async def test_forget_does_not_call_a_pairer_that_stays_busy(hass: HomeAssistant, monkeypatch, caplog):
    monkeypatch.setattr(pairing, "PAIR_BUSY_TIMEOUT", 0.1)
    calls, _busy, scanner = forget_proxy(hass, "on")
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await pairing.async_forget_bond(hass, MAC, PROXY) is False
    assert calls == []
    assert "stays on it" in caplog.text and "WARNING" in caplog.text


async def test_forget_calls_at_once_without_a_busy_entity_or_when_it_is_unavailable(hass: HomeAssistant):
    calls, _busy, scanner = forget_proxy(hass, None)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await pairing.async_forget_bond(hass, MAC, PROXY) is True
    assert len(calls) == 1
    calls.clear()
    busy = proxy_with_busy_entity(hass)
    hass.states.async_set(busy, "unavailable")
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await pairing.async_forget_bond(hass, MAC, PROXY) is True
    assert len(calls) == 1


async def test_removing_an_entry_does_not_wait_for_a_busy_pairer(hass: HomeAssistant):
    calls, busy, scanner = forget_proxy(hass, "on")
    entry = bonded_entry(hass)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await asyncio.wait_for(hass.config_entries.async_remove(entry.entry_id), 5)
        assert calls == []  # removal returned while the forget still waits
        hass.states.async_set(busy, "off")
        await wait_until(lambda: calls)  # a background task is not awaited by async_block_till_done
    assert [dict(c.data) for c in calls] == [{"mac": MAC}]


async def test_forget_leaves_a_bond_made_again_during_the_wait(hass: HomeAssistant):
    calls, busy, scanner = forget_proxy(hass, "on")
    entry = bonded_entry(hass)  # the sensor was paired again: a new bond through the same proxy

    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        forget = hass.async_create_task(pairing.async_forget_bond(hass, MAC.lower(), PROXY.lower()))
        await settle()
        assert not forget.done()  # waiting for the busy pairer
        hass.states.async_set(busy, "off")
        assert await forget is False
    assert calls == []
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        # the entry itself does not count when it is the one being removed
        assert await pairing.async_forget_bond(hass, MAC, PROXY, entry.entry_id) is True
    assert len(calls) == 1


async def test_forgetting_survives_a_missing_proxy_and_a_failing_call(hass: HomeAssistant):
    assert await pairing.async_forget_bond(hass, MAC, PROXY) is False  # no such scanner
    hass.services.async_register("esphome", "proxy_1_forget_pvvx", AsyncMock(side_effect=RuntimeError("boom")))
    scanner = SimpleNamespace(name="proxy-1", source=PROXY)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        assert await pairing.async_forget_bond(hass, MAC, PROXY) is False


async def test_a_sensor_without_a_bond_calls_nothing_on_removal(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MAC, title="ATC", data={CONF_ADDRESS: MAC, CONF_VERSION: 0x59})
    entry.add_to_hass(hass)
    with patch("custom_components.pvvx_ota.async_forget_bond_later") as forget:
        assert await hass.config_entries.async_remove(entry.entry_id)
    forget.assert_not_called()


# -- set_pin keeps the entry in step with the sensor ---------------------------------------------------------------


async def pin_store(hass, bonded):
    """A loaded entry (plain or PIN-bonded) with a fake sensor behind it."""
    client = FakeClient(cfg=SAMPLE)
    entry, _calls, ctx = await setup_cfg_entry(hass, client)
    if bonded:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PIN_BONDED: True, CONF_BONDED_SCANNER: PROXY, CONF_PIN: 111111}
        )
    return entry, client, ctx


def issue(hass, entry, key):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


async def test_set_pin_on_a_bonded_entry_stores_it_and_pairs_again(hass: HomeAssistant, enable_bluetooth, caplog):
    caplog.set_level(logging.DEBUG)
    entry, client, ctx = await pin_store(hass, bonded=True)
    repair = AsyncMock(return_value=True)
    try:
        with patch("custom_components.pvvx_ota.store.async_repair", repair):
            res = await entry.runtime_data.async_set_pin(SECRET_PIN)
        assert res == {"pin_set": True, "paired": True} and client.pin == SECRET_PIN
        assert entry.data[CONF_PIN] == SECRET_PIN and entry.data[CONF_PIN_BONDED] is True
        repair.assert_awaited_once_with(hass, MAC, PROXY, SECRET_PIN)
        assert issue(hass, entry, "pin_bond_lost") is None and issue(hass, entry, "pin_set") is None
        assert str(SECRET_PIN) not in caplog.text
    finally:
        [c.stop() for c in ctx]


@pytest.mark.parametrize("failure", ["no_proxy", "read_fails"])
async def test_set_pin_on_a_bonded_entry_that_cannot_pair_again_raises_the_issue(
    hass: HomeAssistant, enable_bluetooth, failure
):
    entry, client, ctx = await pin_store(hass, bonded=True)
    try:
        with patch("custom_components.pvvx_ota.store.async_repair", AsyncMock(return_value=failure == "read_fails")):
            if failure == "read_fails":
                with patch.object(
                    type(entry.runtime_data), "async_refresh", AsyncMock(side_effect=HomeAssistantError("x"))
                ):
                    res = await entry.runtime_data.async_set_pin(SECRET_PIN)
            else:
                res = await entry.runtime_data.async_set_pin(SECRET_PIN)
        assert res == {"pin_set": True, "paired": False}
        assert entry.data[CONF_PIN] == SECRET_PIN  # kept: Reconfigure or the next automatic re-pair uses it
        assert issue(hass, entry, "pin_bond_lost") is not None
        assert SECRET_PIN not in [
            v for i in ir.async_get(hass).issues.values() for v in i.translation_placeholders.values()
        ]
    finally:
        [c.stop() for c in ctx]


async def test_clearing_the_pin_of_a_bonded_entry_forgets_the_bond(hass: HomeAssistant, enable_bluetooth):
    entry, client, ctx = await pin_store(hass, bonded=True)
    forget = MagicMock()
    try:
        entry.runtime_data._issue("pin_bond_lost")
        with patch("custom_components.pvvx_ota.store.async_forget_bond_later", forget):
            res = await entry.runtime_data.async_set_pin(0)
        assert res == {"pin_set": False} and client.pin == 0
        assert not {CONF_PIN, CONF_PIN_BONDED, CONF_BONDED_SCANNER} & set(entry.data)
        forget.assert_called_once_with(hass, MAC, PROXY)
        assert issue(hass, entry, "pin_bond_lost") is None and issue(hass, entry, "pin_set") is None
    finally:
        [c.stop() for c in ctx]


async def test_set_pin_on_an_unbonded_entry_raises_pin_set_and_clearing_removes_it(
    hass: HomeAssistant, enable_bluetooth
):
    entry, client, ctx = await pin_store(hass, bonded=False)
    try:
        with (
            patch("custom_components.pvvx_ota.store.async_repair", AsyncMock()) as repair,
            patch("custom_components.pvvx_ota.store.pairing_proxies", return_value=[PROXY_OFFER]),
        ):
            res = await entry.runtime_data.async_set_pin(SECRET_PIN)
        assert res == {"pin_set": True} and CONF_PIN not in entry.data and CONF_PIN_BONDED not in entry.data
        assert issue(hass, entry, "pin_set") is not None
        repair.assert_not_awaited()
        with patch("custom_components.pvvx_ota.store.async_forget_bond_later", MagicMock()) as forget:
            await entry.runtime_data.async_set_pin(0)
        assert issue(hass, entry, "pin_set") is None
        forget.assert_not_called()
    finally:
        [c.stop() for c in ctx]


async def test_set_pin_without_a_pairing_proxy_is_refused_and_clearing_is_not(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    caplog.set_level(logging.DEBUG)
    entry, client, ctx = await pin_store(hass, bonded=False)
    try:
        with patch("custom_components.pvvx_ota.store.pairing_proxies", return_value=[]):
            with raises_key("pin_no_pairing_proxy"):
                await entry.runtime_data.async_set_pin(SECRET_PIN)
            assert str(SECRET_PIN) not in caplog.text
            assert client.pin_writes == 0 and issue(hass, entry, "pin_set") is None
            res = await entry.runtime_data.async_set_pin(0)  # clearing needs no proxy
        assert res == {"pin_set": False} and client.pin_writes == 1
    finally:
        [c.stop() for c in ctx]


async def test_set_pin_on_a_bonded_entry_needs_no_proxy_that_offers_pairing(hass: HomeAssistant, enable_bluetooth):
    entry, client, ctx = await pin_store(hass, bonded=True)
    try:
        with (
            patch("custom_components.pvvx_ota.store.pairing_proxies", return_value=[]),
            patch("custom_components.pvvx_ota.store.async_repair", AsyncMock(return_value=True)),
        ):
            res = await entry.runtime_data.async_set_pin(SECRET_PIN)
        assert res == {"pin_set": True, "paired": True} and client.pin == SECRET_PIN
    finally:
        [c.stop() for c in ctx]


async def test_flow_aborts_when_the_first_read_has_no_version(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    with (
        patch("custom_components.pvvx_ota.config_flow.read_cfg", AsyncMock(return_value=(None, None))),
        patch(FLOW_CONN, connections(Linked(cfg=SAMPLE))[0].new),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "not_pvvx"


async def test_flow_aborts_when_the_sensor_is_not_pvvx_after_pairing(hass: HomeAssistant, enable_bluetooth):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), Linked(cfg=SAMPLE))
    reads = [PairingRequiredError("pin"), NotPvvxError("silent")]
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.config_flow.read_cfg", AsyncMock(side_effect=reads)),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["step_id"] == "pin"
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "not_pvvx"


async def test_flow_link_error_after_pairing_is_a_retryable_form_error(hass: HomeAssistant, enable_bluetooth):
    """A dropped link (not silence on a live link) while verifying after pairing is a link problem: retry on the PIN form."""
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), Linked(cfg=SAMPLE))
    reads = [PairingRequiredError("pin"), ProbeLinkError("link dropped")]
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch("custom_components.pvvx_ota.config_flow.read_cfg", AsyncMock(side_effect=reads)),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["step_id"] == "pin"
        r = await submit(hass, r["flow_id"], SECRET_PIN)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "pin" and r["errors"] == {"base": "no_reply"}


async def test_user_step_shows_the_error_and_stays_on_the_form(hass: HomeAssistant, enable_bluetooth):
    with patch("custom_components.pvvx_ota.config_flow.async_discovered_service_info", return_value=[svc()]):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert r["step_id"] == "user"
        with flow_conn(None):
            r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_ADDRESS: MAC})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "user" and r["errors"] == {"base": "cannot_connect"}


# -- B7: a run that does not finish, the package version watch, stale pairing issue ---------------------------


async def test_a_pairer_still_pairing_after_the_wait_is_not_finished_and_not_asked_again(
    hass: HomeAssistant, monkeypatch
):
    monkeypatch.setattr(pairing, "PAIR_BUSY_APPEAR", 0.01)
    monkeypatch.setattr(pairing, "PAIR_AFTER_IDLE", 0.01)
    monkeypatch.setattr(pairing, "PAIR_BUSY_TIMEOUT", 0.05)
    entry = esphome_node(hass)
    busy = node_entity(hass, entry, "binary_sensor", "pvvx pairer busy", "busy")
    result = node_entity(hass, entry, "sensor", "pvvx pair result", "result")
    hass.states.async_set(busy, "on")
    hass.states.async_set(result, "pairing")
    calls = offer(hass, "proxy_1")
    with pytest.raises(pairing.PairConnectError):
        await pairing.async_pair(hass, PROXY_OFFER, MAC, SECRET_PIN, wait=0)
    assert len(calls) == 1  # the pairer may still hold the sensor: no second call


async def test_the_busy_wait_outlasts_the_packages_watchdog():
    from custom_components.pvvx_ota import const

    assert const.PAIR_BUSY_TIMEOUT >= 95
    assert const.PAIRING_PACKAGE_VERSION == 3
    yaml = (Path(__file__).parent.parent / "esphome" / "pvvx_pin_pairing.yaml").read_text()
    assert "lambda: 'return {\"3\"};'" in yaml and "delay: 90s" in yaml
    # the 20 s hold only runs when the link came up
    before_hold = yaml[yaml.index("timeout: 30s") : yaml.index("delay: 20s")]
    assert "return id(pvvx_pairer)->connected();'\n                then:" in before_hold


# -- R5: the outdated-package issue follows the proxy's version sensor ----------------------------------------


async def test_the_outdated_issue_clears_when_the_proxys_version_sensor_changes(hass: HomeAssistant):
    node = esphome_node(hass)
    version = node_entity(hass, node, "sensor", "pvvx package version", "version")
    hass.states.async_set(version, "2")
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)
    unloads: list = []
    entry.async_on_unload = unloads.append  # type: ignore[method-assign]
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        pairing.async_watch_package_version(hass, entry)
    assert package_issue(hass) is not None  # judged at setup
    hass.states.async_set(version, "unavailable")
    await hass.async_block_till_done()
    assert package_issue(hass) is not None  # no verdict while offline
    hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION))
    await hass.async_block_till_done()
    assert package_issue(hass) is None  # cleared without a pairing
    hass.states.async_set(version, "1")
    await hass.async_block_till_done()
    assert package_issue(hass) is not None
    for unsub in unloads:  # unloading the entry drops the listener
        unsub()
    hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION))
    await hass.async_block_till_done()
    assert package_issue(hass) is not None


async def test_the_version_watch_ignores_unbonded_entries_and_proxies_without_the_sensor(hass: HomeAssistant):
    plain = MockConfigEntry(domain=DOMAIN, unique_id=MAC, data={CONF_ADDRESS: MAC, CONF_VERSION: 0x59})
    plain.add_to_hass(hass)
    pairing.async_watch_package_version(hass, plain)
    entry = bonded_entry(hass)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[]):
        pairing.async_watch_package_version(hass, entry)  # proxy not there
    scanner = SimpleNamespace(name="proxy-1", source=PROXY)
    esphome_node(hass)  # an older package: no version sensor, so no verdict (it may just not have loaded yet)
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        pairing.async_watch_package_version(hass, entry)
    assert package_issue(hass) is None


# -- B8: the pairing-failed issue does not outlive the sensor's setup or entry ---------------------------------


async def test_the_pairing_failed_issue_goes_when_the_sensor_is_set_up_or_removed(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    def raise_issue():
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"pin_pairing_failed_{MAC}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pin_pairing_failed",
            translation_placeholders={"name": "ATC", "address": MAC, "flasher_url": "x"},
        )

    def present():
        return ir.async_get(hass).async_get_issue(DOMAIN, f"pin_pairing_failed_{MAC}") is not None

    raise_issue()
    assert present()
    entry, _calls, ctx = await setup_cfg_entry(hass, FakeClient(SAMPLE))  # added without a PIN
    for c in ctx:
        c.stop()
    assert not present()
    raise_issue()
    assert await hass.config_entries.async_remove(entry.entry_id)
    assert not present()


def test_the_package_version_in_the_yaml_matches_the_constant():
    """The major part of the version lambda of the ESPHome package (``X`` or ``X.Y``) is const.PAIRING_PACKAGE_VERSION; they are raised together."""
    import re

    text = (Path(__file__).parent.parent / "esphome" / "pvvx_pin_pairing.yaml").read_text()
    match = re.search(r"""lambda:\s*'return \{"(\d+)(?:\.\d+)?"\};'""", text)
    assert match is not None, "the version lambda of pvvx_pin_pairing.yaml was not found"
    assert int(match[1]) == PAIRING_PACKAGE_VERSION


# -- a flow that ends without an entry forgets the bond it created ----------------------------------------------


def after_delay(hass):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))


async def wait_for(calls):
    for _ in range(40):  # the forget is a background task
        if calls:
            return
        await asyncio.sleep(0.05)


async def open_wrong_pin_dialog(hass):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    r = await submit(hass, r["flow_id"], 111111)
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "pin_wrong"}
    return r


async def test_a_closed_pin_dialog_after_a_pairing_forgets_the_bond(hass: HomeAssistant, enable_bluetooth):
    calls, _busy, scanner = forget_proxy(hass, None)
    ctx, _ = connections(refused(), refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
    ):
        r = await open_wrong_pin_dialog(hass)
        after_delay(hass)
        await hass.async_block_till_done()
        assert calls == []  # the dialog is still open: the user may retry
        hass.config_entries.flow.async_abort(r["flow_id"])
        assert calls == []  # not at once
        after_delay(hass)
        await wait_for(calls)
    assert [dict(c.data) for c in calls] == [{"mac": MAC}]


async def test_a_dialog_closed_while_the_proxy_pairs_still_forgets(hass: HomeAssistant, enable_bluetooth):
    calls, _busy, scanner = forget_proxy(hass, None)
    ctx, _ = connections(refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock(side_effect=HomeAssistantError("x"))),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
    ):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], 111111)
        assert r["errors"] == {"base": "cannot_connect"}
        hass.config_entries.flow.async_abort(r["flow_id"])
        after_delay(hass)
        await wait_for(calls)
    assert len(calls) == 1


async def test_a_closed_pin_dialog_without_a_pairing_forgets_nothing(hass: HomeAssistant, enable_bluetooth):
    calls, _busy, scanner = forget_proxy(hass, None)
    ctx, _ = connections(refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
    ):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        assert r["step_id"] == "pin"
        hass.config_entries.flow.async_abort(r["flow_id"])
        after_delay(hass)
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
    assert calls == []


async def test_a_flow_that_creates_the_entry_keeps_its_bond(hass: HomeAssistant, enable_bluetooth):
    calls, _busy, scanner = forget_proxy(hass, None)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=svc())
    ctx, _ = connections(refused(), Linked(cfg=SAMPLE))
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
        patch("custom_components.pvvx_ota.async_setup_entry", return_value=True),
    ):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
        r = await submit(hass, r["flow_id"], SECRET_PIN)
        after_delay(hass)
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
        await hass.async_block_till_done()  # the reload a reauth/reconfigure schedules must end under the patch
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert calls == []


async def test_a_losing_flow_does_not_forget_the_bond_the_winner_made(hass: HomeAssistant, enable_bluetooth):
    """Two flows of one sensor pair through the same proxy; the winner's entry exists when the loser is aborted."""
    calls, _busy, scanner = forget_proxy(hass, None)
    ctx, _ = connections(refused(), refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
    ):
        r = await open_wrong_pin_dialog(hass)
        hass.config_entries.flow.async_abort(r["flow_id"])  # the loser ends before the winner's entry is there
        bonded_entry(hass)  # the winner's entry, bonded through the same proxy
        after_delay(hass)
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
    assert calls == []


@pytest.mark.parametrize("wrong_pin", [False, True])
async def test_a_closed_reconfigure_flow_of_a_bonded_entry_forgets_nothing(
    hass: HomeAssistant, enable_bluetooth, wrong_pin
):
    calls, _busy, scanner = forget_proxy(hass, None)
    entry = bonded_entry(hass)
    r = await entry.start_reconfigure_flow(hass)
    ctx, _ = connections(refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
    ):
        if wrong_pin:  # paired, still refused: the flow tracked a bond, but the entry holds one through that proxy
            r = await submit(hass, r["flow_id"], 111111)
            assert r["errors"] == {"base": "pin_wrong"}
        hass.config_entries.flow.async_abort(r["flow_id"])
        after_delay(hass)
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
    assert calls == []


async def test_a_closed_flow_does_not_forget_while_another_flow_of_the_sensor_is_open(
    hass: HomeAssistant, enable_bluetooth
):
    calls, _busy, scanner = forget_proxy(hass, None)
    ctx, _ = connections(refused(), refused(), refused())
    with (
        ctx,
        patch("custom_components.pvvx_ota.config_flow.pairing_proxies", return_value=[PROXY_OFFER]),
        patch("custom_components.pvvx_ota.config_flow.async_pair", AsyncMock()),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]),
        patch("custom_components.pvvx_ota.config_flow.async_discovered_service_info", return_value=[svc()]),
    ):
        first = await open_wrong_pin_dialog(hass)
        other = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        other = await hass.config_entries.flow.async_configure(other["flow_id"], {CONF_ADDRESS: MAC})
        assert other["step_id"] == "pin" and other["flow_id"] != first["flow_id"]  # a second dialog of the same sensor
        hass.config_entries.flow.async_abort(first["flow_id"])
        after_delay(hass)
        await hass.async_block_till_done()
        await asyncio.sleep(0.2)
    assert calls == []
