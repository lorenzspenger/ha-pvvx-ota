"""Pairing a PIN sensor through an ESPHome proxy that offers the ``pair_pvvx`` action (docs/pin-sensors.md, esphome/pvvx_pin_pairing.yaml).

Home Assistant cannot enter a passkey itself. The proxy can: its YAML package has a generic ble_client that connects to a
MAC, answers the passkey request with a PIN and keeps the bond in its flash. This module finds such a proxy and calls the
action. The PIN is only passed to that action; it is never logged here."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started
from homeassistant.util import slugify

from .const import (
    CONF_BONDED_SCANNER,
    CONF_PIN_BONDED,
    DOMAIN,
    FORGET_ACTION,
    PAIR_ACTION,
    PAIR_AFTER_IDLE,
    PAIR_ATTEMPTS,
    PAIR_BUSY_APPEAR,
    PAIR_BUSY_TIMEOUT,
    PAIR_WAIT,
    PAIRING_PACKAGE_VERSION,
)
from .errors import ha_error

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PairingProxy:
    """A proxy that hears the sensor and offers the pairing action."""

    source: str  # the proxy's MAC as habluetooth names it (same as the bonded_scanner of an entry)
    name: str
    service: str  # esphome.<service>


VERSION_LABEL = "pvvx package version"  # the end of the original name of the proxy's version sensor
_MAC_SUFFIX = re.compile(r"\s*\(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\)\s*$")


def node_name(scanner_name: str) -> str:
    """The ESPHome node name from a scanner name. habluetooth names an ESPHome proxy "<node> (<MAC>)"; the service is
    named after the node alone."""
    return _MAC_SUFFIX.sub("", scanner_name)


def pairing_proxies(hass: HomeAssistant, address: str) -> list[PairingProxy]:
    """Proxies that currently hear the sensor and offer ``pair_pvvx``, strongest signal first."""
    try:
        found = list(bluetooth.async_scanner_devices_by_address(hass, address, connectable=True))
    except Exception:  # noqa: BLE001 - no usable scanner data: nothing to offer
        return []
    found.sort(key=lambda f: f.advertisement.rssi, reverse=True)
    out: list[PairingProxy] = []
    for item in found:
        scanner = item.scanner
        name = getattr(scanner, "name", None)
        source = getattr(scanner, "source", None)
        if not name or not source:
            continue
        node = node_name(str(name))
        service = f"{slugify(node)}_{PAIR_ACTION}"
        if hass.services.has_service("esphome", service):
            out.append(PairingProxy(source=str(source), name=node, service=service))
    return out


class PairConnectError(HomeAssistantError):
    """The proxy's pairer never reached the sensor (it was not connectable): nothing was paired."""

    def __init__(self, proxy: str, address: str) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key="pair_connect_failed",
            translation_placeholders={"proxy": proxy, "address": address},
        )


def _node_entity(hass: HomeAssistant, node: str, domain: str, label_end: str) -> str | None:
    """Entity of the ESPHome node ``node`` (its config entry's device name) whose name ends with ``label_end``.

    Matched on ``original_name`` (the name the package sets), never on ``name``: that one is what the user typed when
    renaming the entity in Home Assistant.

    Found through the node's config entry, not the device registry: the device there carries only the Wi-Fi MAC, while a
    scanner's source is the Bluetooth MAC."""
    wanted = slugify(node)
    ent_reg = er.async_get(hass)
    for entry in hass.config_entries.async_entries("esphome"):
        if slugify(str(entry.data.get("device_name") or entry.title)) != wanted:
            continue
        for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            label = (entity.original_name or "").lower()
            if entity.domain == domain and label.endswith(label_end):
                return entity.entity_id
    return None


def busy_entity(hass: HomeAssistant, node: str) -> str | None:
    """The "pvvx pairer busy" binary sensor of the proxy node, None if its package has none (older package)."""
    return _node_entity(hass, node, "binary_sensor", "pvvx pairer busy")


def result_entity(hass: HomeAssistant, node: str) -> str | None:
    """The "pvvx pair result" text sensor of the proxy node, None if its package has none."""
    return _node_entity(hass, node, "sensor", "pvvx pair result")  # an ESPHome text sensor is a sensor entity


def version_entity(hass: HomeAssistant, node: str) -> str | None:
    """The "pvvx package version" text sensor of the proxy node, None if its package has none (older package)."""
    return _node_entity(hass, node, "sensor", VERSION_LABEL)


def _outdated_issue_id(node: str) -> str:
    return f"pairing_package_outdated_{slugify(node)}"


_PACKAGE_VERSION_RE = re.compile(r"\s*(\d+)(?:\.\d+)?\s*")


def _package_major(state: str) -> int | None:
    """The major part of a package version state ``X`` or ``X.Y`` (``3.0`` as a numeric sensor may report it), None if it is neither.
    The minor part marks compatible changes and never matters."""
    match = _PACKAGE_VERSION_RE.fullmatch(state)
    return int(match[1]) if match else None


def check_package_version(hass: HomeAssistant, node: str) -> None:
    """Compare the major version of the package on the proxy with ``PAIRING_PACKAGE_VERSION``. Pairing runs either way. A missing or lower major version
    raises a repair issue (and one warning, when the issue is new) that a current package clears (at the next pairing, at setup of a bonded entry and when the proxy's version sensor changes)."""
    entity_id = version_entity(hass, node)
    outdated = True
    if entity_id is not None:
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return  # the proxy is not reporting right now: no verdict
        major = _package_major(state.state)
        outdated = major is None or major < PAIRING_PACKAGE_VERSION  # unparsable counts as outdated
    issue_id = _outdated_issue_id(node)
    if not outdated:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None:
        _LOGGER.warning(
            "The pairing package on %s is older than this integration expects (version %d); pairing still works, but update "
            "the package in the proxy's YAML (see docs/pin-sensors.md)",
            node,
            PAIRING_PACKAGE_VERSION,
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="pairing_package_outdated",
        translation_placeholders={"proxy": node},
    )


def _install_version_watch(hass: HomeAssistant, entry: ConfigEntry, source: str) -> bool:
    """Judge the bonded proxy's package version now and install the listener of its version sensor, dropped with the entry.
    False while the proxy is not among the scanners yet or does not offer the sensor."""
    scanner = next(
        (
            s
            for s in bluetooth.async_current_scanners(hass)
            if str(getattr(s, "source", "")).upper() == str(source).upper()
        ),
        None,
    )
    if scanner is None or not getattr(scanner, "name", None):
        return False
    node = node_name(str(scanner.name))
    entity_id = version_entity(hass, node)
    if entity_id is None:
        return False

    @callback
    def _changed(_event: Event[EventStateChangedData]) -> None:
        check_package_version(hass, node)

    entry.async_on_unload(async_track_state_change_event(hass, [entity_id], _changed))
    check_package_version(hass, node)
    return True


@callback
def async_watch_package_version(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """For an entry bonded through a proxy: judge that proxy's package version now and again whenever its version sensor
    changes, so that the repair issue clears after the user updated the package (and appears if it is old), not only at the next
    pairing. While the proxy is not among the scanners yet (Home Assistant is starting) or does not offer the sensor yet, no
    verdict is made (same as a pairing); the watch is tried again when Home Assistant has started and whenever a package version
    sensor is added. The listeners are dropped with the entry."""
    source = entry.data.get(CONF_BONDED_SCANNER)
    if not entry.data.get(CONF_PIN_BONDED) or not source:
        return
    if _install_version_watch(hass, entry, str(source)):
        return
    unsubs: list[Callable[[], None]] = []
    installed = False

    def _stop_retrying() -> None:
        while unsubs:
            unsubs.pop()()

    @callback
    def _retry(*_args: object) -> None:
        nonlocal installed
        if installed:
            return
        if _install_version_watch(hass, entry, str(source)):
            installed = True
            _stop_retrying()

    @callback
    def _entity_added(event: Event[Any]) -> None:
        if event.data.get("action") != "create":
            return
        added = er.async_get(hass).async_get(str(event.data.get("entity_id", "")))
        if (
            added is not None
            and added.domain == "sensor"
            and (added.original_name or "").lower().endswith(VERSION_LABEL)
        ):
            _retry()

    if (unsub_start := async_at_started(hass, _retry)) is not None:
        unsubs.append(unsub_start)
    unsubs.append(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _entity_added))
    entry.async_on_unload(_stop_retrying)


async def _wait_until_idle(hass: HomeAssistant, entity_id: str) -> None:
    """The proxy's single pairer holds the sensor's one connection until it is OFF: wait for the pairing to finish (the entity
    turns ON right after the call, OFF after the pairer disconnected)."""
    await asyncio.sleep(PAIR_BUSY_APPEAR)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PAIR_BUSY_TIMEOUT
    while loop.time() < deadline:
        state = hass.states.get(entity_id)
        if state is None or state.state != "on":
            break
        await asyncio.sleep(0.5)
    else:
        _LOGGER.warning("%s still busy after %.0f s, going on anyway", entity_id, PAIR_BUSY_TIMEOUT)
    await asyncio.sleep(PAIR_AFTER_IDLE)


async def async_pair(
    hass: HomeAssistant, proxy: PairingProxy, address: str, pin: int, wait: float = PAIR_WAIT
) -> str | None:
    """Have the proxy pair with the sensor and wait until it is done. The call returns at once; pairing takes about 15 s and the
    proxy's pairer then disconnects. Home Assistant must not connect to the sensor before that (one connection per sensor, and
    the pairer's disconnect would kill a link Home Assistant reused), so wait for the proxy's "pvvx pairer busy" entity to go
    OFF, or a fixed ``wait`` if the package on the proxy is older and has none. If the pairer never reached the sensor ("pvvx
    pair result" says "no connection": the sensor was not connectable) the call is repeated once, then PairConnectError. Returns
    that result ("passkey answered", "no passkey asked", ...) or None if the proxy does not report one."""
    check_package_version(hass, proxy.name)
    for attempt in range(PAIR_ATTEMPTS):
        _LOGGER.debug("Asking %s to pair with %s", proxy.name, address)
        try:
            await hass.services.async_call("esphome", proxy.service, {"mac": address, "pin": pin}, blocking=True)
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001
            raise ha_error("pair_call_failed", proxy=proxy.name, error=type(err).__name__) from err
        busy = busy_entity(hass, proxy.name)
        if busy is None:
            _LOGGER.debug("%s has no pairer-busy entity, waiting %.0f s", proxy.name, wait)
            await asyncio.sleep(wait)
            return None
        await _wait_until_idle(hass, busy)
        result = result_entity(hass, proxy.name)
        state = None if result is None else hass.states.get(result)
        if state is not None and state.state == "pairing":
            # still running after the longest the package can take (its watchdog stops a run after 90 s): not finished, and
            # the pairer may still hold the sensor's connection, so do not ask again
            _LOGGER.warning("%s is still pairing with %s after %.0f s", proxy.name, address, PAIR_BUSY_TIMEOUT)
            raise PairConnectError(proxy.name, address)
        if state is None or state.state not in ("no connection", "timeout"):
            return None if state is None else state.state
        _LOGGER.debug(
            "%s could not reach %s for pairing (attempt %d of %d)", proxy.name, address, attempt + 1, PAIR_ATTEMPTS
        )
    raise PairConnectError(proxy.name, address)


async def async_repair(hass: HomeAssistant, address: str, source: str, pin: int) -> bool:
    """Pair again through the proxy ``source`` (the one that holds the bond) with a stored PIN. False if that proxy does not
    offer the action now or the call fails; True once the pairing was started and given time to finish."""
    proxy = next((p for p in pairing_proxies(hass, address) if p.source.upper() == source.upper()), None)
    if proxy is None:
        return False
    try:
        await async_pair(hass, proxy, address, pin)
    except HomeAssistantError as err:
        _LOGGER.debug("Pairing %s again through %s failed: %s", address, proxy.name, err)
        return False
    return True


def _bonded_again(hass: HomeAssistant, address: str, source: str, exclude_entry_id: str | None) -> bool:
    """True if an entry of this integration for the sensor is bonded through the proxy ``source``."""
    return any(
        e.entry_id != exclude_entry_id
        and str(e.data.get(CONF_ADDRESS, "")).upper() == address.upper()
        and e.data.get(CONF_PIN_BONDED)
        and str(e.data.get(CONF_BONDED_SCANNER, "")).upper() == source.upper()
        for e in hass.config_entries.async_entries(DOMAIN)
    )


async def _wait_until_not_busy(hass: HomeAssistant, entity_id: str) -> bool:
    """True once the pairer-busy entity is not ON (unknown and unavailable count as idle), False if it is still ON after
    ``PAIR_BUSY_TIMEOUT``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PAIR_BUSY_TIMEOUT
    while True:
        state = hass.states.get(entity_id)
        if state is None or state.state != "on":
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.5)


@callback
def async_forget_bond_later(
    hass: HomeAssistant, address: str, source: str, exclude_entry_id: str | None = None
) -> None:
    """Run ``async_forget_bond`` as a background task of Home Assistant (not of a config entry: the entry may already be gone)
    and return at once. The forget may have to wait up to
    ``PAIR_BUSY_TIMEOUT`` for a pairing on the proxy to end, which neither entry removal nor clearing the PIN may block on.
    Both callers ignore the result (best effort), so nothing is lost by not awaiting it."""
    hass.async_create_background_task(
        async_forget_bond(hass, address, source, exclude_entry_id), f"pvvx_ota forget bond {address}"
    )


async def async_forget_bond(
    hass: HomeAssistant, address: str, source: str, exclude_entry_id: str | None = None
) -> bool:
    """Ask the proxy ``source`` (the one that holds the bond) to forget its bond with the sensor, when its package offers the
    ``forget_pvvx`` action (v0.23.0-beta.3 and later; an older package has no such action and keeps the bond, see
    docs/pin-sensors.md). Best effort: True only if the call went through. The proxy need not hear the sensor, so it is
    found among the Bluetooth scanners, not among the ones that hear it.

    The package's ``forget_pvvx`` returns silently while the proxy's pairer is busy, so the call waits (at most
    ``PAIR_BUSY_TIMEOUT``) until the *pvvx pairer busy* entity is OFF; a proxy without that entity is called at once. If it
    stays busy the action is not called and the bond stays on the proxy. Use ``async_forget_bond_later`` where the wait
    must not block.

    The forget may run long after it was asked for. If an entry of the same sensor is bonded through the same proxy by then
    (the PIN was set again, or the sensor was added again with a PIN), that bond is a new one and is left alone. A removed
    entry may still be listed while its removal runs: pass its id as ``exclude_entry_id``."""
    for scanner in bluetooth.async_current_scanners(hass):
        if str(getattr(scanner, "source", "")).upper() != source.upper():
            continue
        service = f"{slugify(node_name(str(getattr(scanner, 'name', '') or '')))}_{FORGET_ACTION}"
        if not hass.services.has_service("esphome", service):
            _LOGGER.info(
                "The proxy %s offers no %s action (older pairing package): the bond of %s stays on it",
                scanner.name,
                FORGET_ACTION,
                address,
            )
            return False
        busy = busy_entity(hass, node_name(str(getattr(scanner, "name", "") or "")))
        if busy is not None and not await _wait_until_not_busy(hass, busy):
            _LOGGER.warning(
                "The proxy %s was still pairing after %.0f s: the bond of %s stays on it",
                scanner.name,
                PAIR_BUSY_TIMEOUT,
                address,
            )
            return False
        if _bonded_again(hass, address, source, exclude_entry_id):
            _LOGGER.debug("The bond of %s on %s now belongs to a new pairing: not forgotten", address, scanner.name)
            return False
        try:
            await hass.services.async_call("esphome", service, {"mac": address}, blocking=True)
        except Exception as err:  # noqa: BLE001 - best effort while an entry is being removed
            _LOGGER.debug("Could not call esphome.%s: %s", service, type(err).__name__)
            return False
        _LOGGER.info("Asked the proxy %s to forget its bond with %s", scanner.name, address)
        return True
    _LOGGER.info("The proxy %s is not available: the bond of %s stays on it", source, address)
    return False
