"""pvvx ATC_MiThermometer firmware updates over Home Assistant's Bluetooth stack."""

from __future__ import annotations

import logging

from homeassistant.components import persistent_notification
from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_BONDED_SCANNER,
    CONF_PIN_BONDED,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    FIRST_READ_STAGGER,
)
from .errors import not_ready
from .pairing import async_forget_bond_later, async_watch_package_version
from .shared import PvvxConfigEntry, Shared, get_shared
from .store import ConfigStore
from .update import async_register_services

__all__ = ["DOMAIN", "PvvxConfigEntry", "Shared", "get_shared"]

_LOGGER = logging.getLogger(__name__)

ISSUE_KEYS = (
    "adv_type_changed",
    "calibration_not_carried",
    "comfort_not_carried",
    "encryption_changed",
    "encryption_key_replaced",
    "encryption_restore_failed",
    "firmware_unverified",
    "flash_unconfirmed",
    "pin_bond_lost",
    "pin_erased_after_flash",
    "pin_proxy_missing",
    "pin_set",
    "reset_defaults",
    "settings_differ_after_flash",
    "tx_power_vbat_coin_cell",
)
PLATFORMS = [Platform.UPDATE, Platform.NUMBER, Platform.SELECT, Platform.SWITCH, Platform.BUTTON, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the entity service."""
    async_register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: PvvxConfigEntry) -> bool:
    """Bring an entry written by an older version up to the current version. 1.1 -> 1.2 changes nothing: it only marks the
    entry data and options layout that 1.0 keeps. An entry of a newer major version (downgrade) is refused."""
    if entry.version > CONFIG_ENTRY_VERSION:
        _LOGGER.error(
            "%s: entry version %s.%s is newer than this integration supports",
            entry.title,
            entry.version,
            entry.minor_version,
        )
        return False
    if entry.minor_version < CONFIG_ENTRY_MINOR_VERSION:
        old = f"{entry.version}.{entry.minor_version}"
        hass.config_entries.async_update_entry(entry, minor_version=CONFIG_ENTRY_MINOR_VERSION)
        _LOGGER.info("%s: migrated config entry from %s to %s.%s", entry.title, old, entry.version, entry.minor_version)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PvvxConfigEntry) -> bool:
    """Set up a sensor. No Bluetooth connection is made here: the entities are decided from the stored board and version, and
    the first read of the configuration block runs in the background (ConfigStore.async_first_read)."""
    address: str = entry.data[CONF_ADDRESS]
    # cheap test-before-setup: some connectable scanner has to have heard the sensor lately
    if async_ble_device_from_address(hass, address, connectable=True) is None:
        raise not_ready("sensor_not_heard", name=entry.title, address=address)
    for key in ("encryption_changed", "reset_defaults"):  # notifications of 0.25.0-beta.1, repair issues again since
        persistent_notification.async_dismiss(hass, f"{DOMAIN}_{key}_{entry.entry_id}")
    if address:
        # a sensor that is set up has no unresolved pairing failure: it was added without a PIN, or paired since
        ir.async_delete_issue(hass, DOMAIN, f"pin_pairing_failed_{address}")
    async_watch_package_version(hass, entry)
    store = ConfigStore(hass, entry)
    entry.runtime_data = store
    store.async_watch_bthome()  # an encryption_changed issue left over from before a restart
    entry.async_on_unload(store.async_unwatch_bthome)
    entry.async_on_unload(store.async_watch_issues())  # ignoring a settings repair keeps the current settings
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _remove_empty_own_devices(hass, entry)
    _schedule_first_read(hass, entry, store)
    return True


def _schedule_first_read(hass: HomeAssistant, entry: PvvxConfigEntry, store: ConfigStore) -> None:
    """One background read per entry: right away when HA is already running (reload, new entry), else after HA has started,
    the entries spaced FIRST_READ_STAGGER apart so that they do not all hit the proxies at once."""
    if hass.state is CoreState.running:
        delay = 0.0
    else:
        entries = hass.config_entries.async_entries(DOMAIN)
        delay = FIRST_READ_STAGGER * (entries.index(entry) if entry in entries else 0)

    @callback
    def start(_hass: HomeAssistant) -> None:
        store.first_read = entry.async_create_background_task(
            hass, store.async_first_read(delay), "pvvx_ota first read"
        )

    if (unsub := async_at_started(hass, start)) is not None:
        entry.async_on_unload(unsub)


def _remove_empty_own_devices(hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
    """Drop devices this entry created earlier that no longer hold an entity (entity moved to BTHome's)."""
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if not er.async_entries_for_device(ent_reg, device.id, include_disabled_entities=True):
            dev_reg.async_remove_device(device.id)


async def async_remove_entry(hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
    """The entry is gone for good: so are its repair issues."""
    for key in ISSUE_KEYS:
        ir.async_delete_issue(hass, DOMAIN, f"{key}_{entry.entry_id}")
    if entry.data.get(CONF_ADDRESS):
        ir.async_delete_issue(hass, DOMAIN, f"flash_failed_{entry.data[CONF_ADDRESS]}")
        ir.async_delete_issue(hass, DOMAIN, f"pin_pairing_failed_{entry.data[CONF_ADDRESS]}")
    if entry.data.get(CONF_PIN_BONDED) and entry.data.get(CONF_BONDED_SCANNER) and entry.data.get(CONF_ADDRESS):
        async_forget_bond_later(hass, entry.data[CONF_ADDRESS], entry.data[CONF_BONDED_SCANNER], entry.entry_id)
    if not [e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id]:
        for domain, issue_id in list(ir.async_get(hass).issues):
            if domain == DOMAIN and issue_id.startswith("pairing_package_outdated_"):
                ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_unload_entry(hass: HomeAssistant, entry: PvvxConfigEntry) -> bool:
    """Unload."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        entry.runtime_data.async_close()
        get_shared(hass).links.pop(entry.data.get(CONF_ADDRESS, ""), None)  # the last proxy it was reached through
    return unloaded
