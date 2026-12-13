"""Per-sensor configuration state: cached 0x55 block, batched read-modify-write, snapshot/restore."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache
from homeassistant.components import bluetooth
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event
from homeassistant.util import dt as dt_util

from . import calib as calibmod
from . import clock as clockmod
from . import comfort as comfortmod
from . import config as cfgmod
from . import drift as driftmod
from . import services as servicesmod
from .const import (
    CONF_AUTO_CLOCK_SYNC,
    CONF_AUTO_RESTORE_ENCRYPTION,
    CONF_BONDED_SCANNER,
    CONF_CALIB_KNOWN,
    CONF_CARRY_CALIB,
    CONF_CARRY_COMFORT,
    CONF_CARRY_STEP,
    CONF_CLOCK_LAST_SET,
    CONF_HW_ID,
    CONF_LOST_CALIB,
    CONF_PIN,
    CONF_PIN_BONDED,
    CONF_SERVICES,
    CONF_SNAPSHOT,
    CONF_VERIFY_PENDING,
    CONF_VERSION,
    DOMAIN,
    FIRST_READ_RETRY,
    KEY_WRITEBACK_RETRY,
    POST_FLASH_QUIET,
)
from .device import SilentLinkError, async_connected
from .errors import ha_error, ota_error, validation_error
from .flash_session import FlashSession
from .ota import OtaError, PairingRequiredError, fmt_version, parse_cfg, read_cfg_raw, send_command, write_cfg
from .pairing import async_forget_bond_later, async_repair, pairing_proxies
from .registry import find_bthome_device
from .shared import get_shared

_LOGGER = logging.getLogger(__name__)
PROXY_MISSING_READS = 3  # failed reads in a row before "paired proxy gone" becomes a repair issue
REBOOT_REPLY_TIMEOUT = 5.0
REBOOT_QUIET = 30.0  # s without other connections after the reboot command
REBOOT_WATCH = 30.0  # s to look for the first advertisement afterwards (log only)
CLOCK_TIMEOUT = 5.0
CALIB_TIMEOUT = 5.0
RELOAD_RECHECK = 10.0  # seconds between looks at whether a postponed reload may go ahead
BATCH_WINDOW = 2.0  # seconds: changes arriving within this window share one connection


async def require_stored_key(client: BleakClientWithServiceCache) -> bytes:
    """Read-only check (command 0x18 alone) that the sensor still holds a key; a missing one answers 0xff or zeros.
    Returns the key for the one caller that carries it over a flash across the EEPROM rewrite (``ConfigStore.prepare_carry``);
    everybody else drops it. It is never logged."""
    reply = await send_command(client, b"\x18", 0x18, log=False)
    if len(reply) < 17 or set(reply[1:17]) <= {0, 0xFF}:
        raise ha_error("encryption_key_gone")
    return bytes(reply[1:17])


async def write_key_checked(
    client: BleakClientWithServiceCache, key: bytes, name: str, old: bytes | None = None
) -> None:
    """Write ``key`` with command 0x18 and make sure the sensor holds it afterwards. Never logs or raises the key.

    A reply with another key is "not accepted". When the reply is lost, the key is read back (0x18 alone, read-only) in the same
    connection: the intended key counts as written, the key from before (``old``, when known) as "nothing changed, try again",
    anything else or no answer as a key nobody knows."""
    try:
        reply = await send_command(client, b"\x18" + key, 0x18, log=False)
    except OtaError:
        try:
            held = bytes((await send_command(client, b"\x18", 0x18, log=False))[1:17])
        except OtaError as err:
            raise ha_error("key_write_unknown", name=name) from err
        if held == key:
            return
        raise ha_error(
            "key_write_failed" if old is not None and held == old else "key_write_other", name=name
        ) from None
    if bytes(reply[1:17]) != key:
        raise ha_error("key_not_accepted", name=name)


def _snapshot_block(snap: dict[str, Any]) -> bytes | None:
    """The whole block kept with the snapshot, None for a snapshot taken before it was kept (or a broken value)."""
    try:
        return bytes.fromhex(snap["block"]) if isinstance(snap.get("block"), str) else None
    except ValueError:
        return None


@dataclass
class _CarryWork:
    """What the post-flash work across the 5.7/5.8 boundary still has to do; it survives retries of the connection."""

    key: bytes | None = field(repr=False)  # the carried key (memory only), None: nothing to carry; never in the repr
    flag: bool  # switch encryption on after the key (the option); the key is written either way
    calib: calibmod.Coef | None
    changes: dict[str, int]
    step: int | None = None  # the carried clock tick step; written once per connection until the sensor answers
    block: bytes | None = (
        None  # the block before the flash: every byte both layouts share is written back (carry_block)
    )
    key_accepted: bool = False  # the sensor holds the key
    key_done: bool = False  # ... and the flag is as wanted
    calib_done: bool = False
    calib_lost: bool = False  # cannot be carried (older firmware, other chip): nothing to retry
    settings_done: bool = False
    step_done: bool = (
        False  # the sensor answered the write (right or wrong): not part of ``finished``, no retry of its own
    )
    comfort: bytes | None = None  # the carried comfort parameters (8 bytes of command 0x20)
    comfort_done: bool = False
    comfort_lost: bool = False  # the sensor does not take them (no such command, or it reports other values): no retry

    def __post_init__(self) -> None:
        self.settings_done = not self.changes and self.block is None

    @property
    def finished(self) -> bool:
        return (
            (self.key is None or self.key_done)
            and (self.calib is None or self.calib_done or self.calib_lost)
            and (self.comfort is None or self.comfort_done or self.comfort_lost)
            and self.settings_done
        )


class ConfigStore:
    """Holds what we know of one sensor's configuration. Never polls: reads happen at setup, after a flash
    and on the refresh button."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.address: str = entry.data[CONF_ADDRESS]
        self.name = entry.title
        self.raw: bytes | None = None
        self._listeners: list[Callable[[], None]] = []
        self._pending: dict[str, int] = {}
        self._flush: asyncio.Task[None] | None = None
        self._proxy_missing_reads = 0  # failed reads in a row because the paired proxy does not see the sensor
        self._unreachable = False  # a read failed and none worked since: logged once, and once more when it is back
        self._writing = False  # the running flush has taken its batch and is on the wire: new changes need the next one
        self.flash_latest: Callable[[], Awaitable[None]] | None = (
            None  # set by the update entity (same path as Install)
        )
        self.last_clock: dict[str, Any] | None = None  # what the last clock sync did (diagnostics)
        self.last_clock_read: dict[str, Any] | None = None  # the last clock read (diagnostics)
        self._last_clock_set: datetime | None = None  # when this run last set the sensor's clock (memory only)
        self.drift = driftmod.ClockDrift(on_measure=self.async_notify)  # clock drift calibration (drift.py)
        self.calib: calibmod.Coef | None = None  # sensor coefficients (command 0x25), None if not readable here
        self.last_flash: dict[str, Any] | None = None  # timings/result of the last flash (diagnostics)
        self.quiet_until = 0.0  # event-loop time until which nothing else should connect (the sensor is rebooting after a flash, a reboot or a setting): the one quiet period
        self._unwatch: Callable[[], None] | None = None  # BTHome readings watched while encryption_changed is open
        self.first_read: asyncio.Task[None] | None = None  # the background first read of this setup (tests await it)
        self.read_seq = (
            0  # counts the reads that set ``raw`` (a notification without a new read must not settle anything)
        )
        self.session: FlashSession | None = None  # the flash (or the post-flash check) of this sensor that is under way
        self._closed = False  # the entry was unloaded: a batch still waiting for its window is dropped
        self._reload_wait: asyncio.Task[None] | None = (
            None  # a reload postponed until the flash and its check have ended
        )
        self._migrate_snapshot()

    # -- state ---------------------------------------------------------
    @property
    def hw_id(self) -> int | None:
        return self.entry.data.get(CONF_HW_ID)

    @property
    def capabilities(self) -> set[str]:
        return cfgmod.capabilities(self.raw, self.hw_id, servicesmod.has_screen(self.entry))

    @property
    def flashing(self) -> bool:
        """This sensor's image is going over right now. (``shared.flashing``: some sensor's is; that blocks every write.)"""
        return get_shared(self.hass).flashing_address == self.address

    @callback
    def async_close(self) -> None:
        """The entry was unloaded: a batch still waiting for its window is dropped when it wakes."""
        self._closed = True
        self._pending = {}

    def async_stop(self) -> None:
        """Home Assistant is stopping: a waiting batch and the first read are cancelled now (callers waiting for the batch get
        the unloaded error), not left for the shutdown to cancel."""
        self.async_close()
        for task in (self._flush, self.first_read):
            if task is not None and not task.done():
                task.cancel()

    @property
    def reload_busy(self) -> bool:
        """This sensor is being flashed or its post-flash check is pending (also after a restart, before the resumed check has
        opened its session: the marker is still in the entry): an unload now would cancel the work."""
        return self.flashing or self.session is not None or CONF_VERIFY_PENDING in self.entry.data

    @callback
    def async_reload_when_idle(self, still_needed: Callable[[], bool]) -> None:
        """Reload the entry, but not while ``reload_busy``: the unload would cancel the transfer before the end marker.
        A postponed reload looks again every RELOAD_RECHECK seconds and asks ``still_needed`` before it goes ahead, since the
        registry may have changed back meanwhile. The background task is cancelled with the entry."""
        if self._reload_wait is not None and not self._reload_wait.done():
            return
        if not self.reload_busy:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            return
        _LOGGER.debug("%s: reload postponed until the flash and its check have ended", self.name)

        async def wait() -> None:
            while self.reload_busy:  # noqa: ASYNC110 - polled: the end of a flash is signalled in code owned elsewhere
                await asyncio.sleep(RELOAD_RECHECK)
            if still_needed():
                self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

        self._reload_wait = self.entry.async_create_background_task(self.hass, wait(), "pvvx_ota deferred reload")

    @property
    def entry_alive(self) -> bool:
        """The entry is still registered: a removed one is never written to."""
        return self.hass.config_entries.async_get_entry(self.entry.entry_id) is self.entry

    @property
    def available(self) -> bool:
        return self.raw is not None and cfgmod.is_verified(self.raw) and not self.flashing

    def value(self, key: str) -> int | None:
        """Current value, with not-yet-written changes shown optimistically."""
        if key in self._pending:
            return self._pending[key]
        return cfgmod.get(self.raw, key) if self.raw is not None and cfgmod.is_verified(self.raw) else None

    @property
    def snapshot(self) -> dict[str, Any] | None:
        return self.entry.data.get(CONF_SNAPSHOT)

    @property
    def settled(self) -> bool:
        """The snapshot has done its job (or none exists): Restore is never offered and the settings repairs do not come back.
        A snapshot without the flag (taken before this existed) is settled; ``_migrate_snapshot`` decides at setup."""
        snap = self.snapshot
        return snap is None or bool(snap.get("settled", True))

    @property
    def can_restore(self) -> bool:
        """Only while the snapshot is unsettled: the settings differ from it, or the encryption flag that was on is off now."""
        return not self.settled and (self._fields_differ() or self._crypto_lost())

    def _set_snapshot_flags(self, **flags: bool) -> None:
        snap = self.snapshot
        if not snap or all(snap.get(k) == v for k, v in flags.items()):
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_SNAPSHOT: {**snap, **flags}}
        )

    def _settle(self) -> None:
        """The comparison is over (matched, restored, or the user keeps the current settings): the next flash or reset takes a new
        snapshot. The settings repairs go away and stay away."""
        if self.snapshot is None or self.settled or not self.entry_alive:
            return
        self._set_snapshot_flags(settled=True, compared=True)
        self._clear_issue("settings_differ_after_flash")
        self._clear_issue("reset_defaults")
        _LOGGER.debug("%s: settings snapshot settled", self.name)

    def _migrate_snapshot(self) -> None:
        """A snapshot from before the flag existed is settled, unless a settings repair of this sensor is open (and not ignored):
        then the comparison is still outstanding."""
        snap = self.snapshot
        if snap is None or "settled" in snap:
            return
        registry = ir.async_get(self.hass)
        pending = False
        for key in ("reset_defaults", "settings_differ_after_flash"):
            issue = registry.async_get_issue(DOMAIN, f"{key}_{self.entry.entry_id}")
            pending = pending or (issue is not None and issue.active and issue.dismissed_version is None)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_SNAPSHOT: {**snap, "settled": not pending, "compared": pending}},
        )

    @callback
    def async_watch_issues(self) -> Callable[[], None]:
        """Ignoring one of the settings repairs means "keep the current settings": the snapshot is settled."""
        mine = {f"{key}_{self.entry.entry_id}" for key in ("reset_defaults", "settings_differ_after_flash")}
        calibration = f"calibration_not_carried_{self.entry.entry_id}"

        @callback
        def updated(event: Event[Any]) -> None:
            data = event.data
            if (
                data.get("domain") != DOMAIN
                or data.get("issue_id") not in (*mine, calibration)
                or data.get("action") != "update"
            ):
                return
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, data["issue_id"])
            if issue is not None and issue.dismissed_version is not None:
                if data["issue_id"] == calibration:
                    self.clear_calibration_issue()  # ignored: the saved offsets are dropped (the issue stays out of sight)
                else:
                    self._settle()

        return self.hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, updated)

    def _crypto_lost(self) -> bool:
        """The snapshot had encryption on and the (known, verified) block has it off: restore may switch it on again."""
        snap = self.snapshot
        raw = self.raw
        if not snap or self.settled or not snap.get("crypto") or raw is None or not cfgmod.is_verified(raw):
            return False
        if self._issue_open("encryption_key_replaced"):
            return False  # the key on the sensor is not the one BTHome has: the flag alone must not be switched on
        return self.available and cfgmod.get(raw, "adv_crypto") == 0

    def _fields_differ(self) -> bool:
        """Needs only the stored snapshot. The settings are compared when the block is known; before the first read (no
        settings entity enabled) everything is written back, and the write starts from a fresh read anyway."""
        snap = self.snapshot
        if not snap or self.settled or self.flashing:
            return False
        restorable = self._restorable(snap)
        if self.raw is None:
            return bool(restorable)
        return self.available and any(self.value(k) != v for k, v in restorable.items())

    def _restorable(self, snap: dict[str, Any]) -> dict[str, int]:
        caps = self.capabilities or self.stored_capabilities()
        return {k: v for k, v in snap.get("fields", {}).items() if k in caps}

    def stored_capabilities(self) -> set[str]:
        """Capabilities from the version and board stored in the entry (what entity.wanted decides from)."""
        return cfgmod.capabilities_for(
            self.entry.data.get(CONF_VERSION), self.hw_id, servicesmod.has_screen(self.entry)
        )

    # -- listeners -----------------------------------------------------
    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def async_notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    # -- updating from a read ------------------------------------------
    @callback
    def set_raw(self, raw: bytes) -> None:
        """Record a freshly read block (and the version/hardware id it carries)."""
        if not self.entry_alive:  # a late result after the entry was removed
            _LOGGER.debug("%s: entry is gone, read result dropped", self.name)
            return
        self.raw = raw
        self.read_seq += 1  # a fresh read: the update entity settles an unconfirmed flash on it
        if self._unreachable:
            self._unreachable = False
            _LOGGER.info("%s is reachable again", self.name)
        self._clear_issue("pin_bond_lost")
        self._proxy_missing_reads = 0
        self._clear_issue("pin_proxy_missing")
        if not self.entry.data.get(CONF_PIN_BONDED):
            self._clear_issue("pin_set")  # the read worked without a PIN: it was removed elsewhere
        self._clear_fixed_issues(raw)
        ver, hw = parse_cfg(raw)
        if cfgmod.vbat_on_coin_cell(raw, hw):
            self._issue("tx_power_vbat_coin_cell")
        elif cfgmod.is_verified(raw):
            # a read shows VANT (or another board): changed here or with another tool
            self._clear_issue("tx_power_vbat_coin_cell")
        self._check_stranded_carry(raw)
        if ver is not None and (self.entry.data.get(CONF_VERSION), self.entry.data.get(CONF_HW_ID)) != (ver, hw):
            had_coef = (self.entry.data.get(CONF_VERSION) or 0) >= calibmod.MIN_VERSION
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_VERSION: ver, CONF_HW_ID: hw}
            )
            if (ver >= calibmod.MIN_VERSION) != had_coef:
                # the offset numbers exist from 4.8 on and are created at setup only: reload so they appear or go
                self.async_reload_when_idle(
                    lambda: ((self.entry.data.get(CONF_VERSION) or 0) >= calibmod.MIN_VERSION) != had_coef
                )
        self.async_notify()

    def _check_stranded_carry(self, raw: bytes) -> None:
        """A flash across the EEPROM rewrite was started with encryption on, but nobody carries the key any more (Home Assistant
        restarted before the version check): the sensor now holds a new key and has encryption off."""
        snap = self.snapshot
        if not snap or not snap.get("pending_key") or self.carry_active or self.flashing:
            return
        if not cfgmod.crosses_eep_boundary(snap.get("version"), cfgmod.version_of(raw)):
            return
        self._drop_pending()
        if cfgmod.is_verified(raw) and cfgmod.get(raw, "adv_crypto") == 0:
            _LOGGER.warning("%s: the flash replaced the encryption key and it could not be carried over", self.name)
            self._issue("encryption_key_replaced")

    def _drop_pending(self) -> None:
        snap = self.snapshot
        if snap and snap.get("pending_key"):
            rest = {k: v for k, v in snap.items() if k != "pending_key"}
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_SNAPSHOT: rest})

    def _clear_fixed_issues(self, raw: bytes) -> None:
        """Issues whose cause a read shows to be gone, however it was fixed (here or with another tool)."""
        if not cfgmod.is_verified(raw):
            return
        self._clear_issue("firmware_unverified")
        if cfgmod.get(raw, "adv_type") == 3:
            self._clear_issue("adv_type_changed")
        if cfgmod.get(raw, "adv_crypto") == 1:
            self._clear_issue("encryption_restore_failed")
        if not self._fields_differ():
            self._clear_issue("settings_differ_after_flash")
        snap = self.snapshot
        if snap and snap.get("compared") and not self.settled and not self.flashing and not self.can_restore:
            self._settle()  # the differences the first comparison found are gone again
        if self._matches_snapshot(raw) and not self._crypto_lost():  # encryption off again is still part of the reset
            self._clear_issue("reset_defaults")

    def _matches_snapshot(self, raw: bytes | None) -> bool:
        """A snapshot exists and no restorable field of this block differs from it (encryption is not part of this)."""
        snap = self.snapshot
        if not snap or raw is None or not cfgmod.is_verified(raw):
            return False
        return all(cfgmod.get(raw, k) == v for k, v in self._restorable(snap).items())

    @callback
    def take_snapshot(self) -> None:
        """Remember the settings before a flash (a flash can reset them); restoring is the user's call."""
        if self.raw is None or not cfgmod.is_verified(self.raw):
            return
        snap = {
            "version": cfgmod.version_of(self.raw),
            "fields": cfgmod.snapshot(self.raw, self.hw_id, servicesmod.has_screen(self.entry)),
            # whether BTHome encryption was on (the flag only; a flash clears it, the key stays on the sensor)
            "crypto": cfgmod.get(self.raw, "adv_crypto"),
            # the whole block (not secret): a flash across 5.7/5.8 writes back every byte whose meaning both versions share
            "block": self.raw.hex(),
            "settled": False,  # until the first comparison after the flash or reset, or the user keeps the current settings
            "compared": False,
        }
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_SNAPSHOT: snap})
        _LOGGER.debug("%s: settings snapshot taken: %s", self.name, snap)

    # -- the flash session -------------------------------------------------
    @property
    def carry_active(self) -> bool:
        return self.session is not None and self.session.carry_active

    def begin_flash(self, inherit: bool = False) -> FlashSession:
        """A flash starts (connection open, block read): remember the settings and open the session that owns the flash state.
        A session that is still waiting for its check is replaced (its timer stops, its carried key is dropped).
        ``inherit``: an earlier flash is unconfirmed, so what it held is still the state to return to: the snapshot stays
        (the sensor now shows the post-flash block) and the key and coefficients its session carries move to the new one."""
        old = self.session if inherit else None
        carried = (
            None
            if old is None
            else (old.carry_key, old.carry_calib, old.carry_active, old.carry_step, old.carry_comfort)
        )  # read before end_session clears them
        prior_snapshot = self.snapshot  # what a flash that fails before the end marker puts back
        persisted = calibmod.load(self.entry.data.get(CONF_CARRY_CALIB)) if inherit else None
        persisted_step = self._persisted_step() if inherit else None
        persisted_comfort = self._persisted_comfort() if inherit else None
        self.end_session(keep_persisted_calib=inherit)
        if inherit and self.snapshot:
            self._set_snapshot_flags(
                settled=False, compared=False
            )  # the earlier flash was never compared: still outstanding
        else:
            self.take_snapshot()
        session = self.session = FlashSession(self)
        session.prior_snapshot = prior_snapshot
        key, calib, active, step, comfort = carried if carried is not None else (None, None, False, None, None)
        if inherit and calib is None:
            calib = persisted  # after a restart the coefficients are in the entry data only
        if inherit and step is None:
            step = persisted_step
        if inherit and comfort is None:
            comfort = persisted_comfort
        if step is not None:
            session.set_carry_step(step)
        if comfort is not None:
            session.set_carry_comfort(comfort)
        if key is not None:
            session.set_carry_key(key)
        if calib is not None:
            session.set_carry_calib(calib)
        session.carry_active = active
        session.inherited = inherit and (
            key is not None or calib is not None or step is not None or comfort is not None or active
        )
        session.transfer_task = asyncio.current_task()
        session.transferring = True
        return session

    def rollback_snapshot(self, session: FlashSession) -> None:
        """A flash ended before the end marker: the sensor still has the settings the snapshot of that flash holds, so there is
        nothing to compare or restore. The snapshot from before the flash is put back (one that was still waiting for Restore
        stays so); without an earlier one the new snapshot is settled."""
        if not self.entry_alive:
            return
        prior = session.prior_snapshot
        if prior is None:
            self._settle()
        elif self.snapshot != prior:
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_SNAPSHOT: prior})

    def after_flash_crashed(self, carried: bool) -> None:
        """The after-flash work raised something unexpected: if a key was carried over the EEPROM boundary (``carried``, read
        before the work, which drops the carry itself) it is not known to be written, so the user is told the key was replaced."""
        if self.entry_alive and carried:
            self._issue("encryption_key_replaced")

    def settle_failed_flash(self) -> None:
        """The check found the old version: the image was not applied, so the snapshot of that flash has nothing to compare."""
        self._settle()

    def open_session(self, expected: int | None = None, unverified: bool = False) -> FlashSession:
        """The session of a post-flash check that starts without a flash of this run (setup after a restart)."""
        if self.session is None:
            self.session = FlashSession(self, expected, unverified)
        return self.session

    def end_session(self, session: FlashSession | None = None, keep_persisted_calib: bool = False) -> None:
        """The flash or its check is over: stop its timer and drop everything it held (``session``: only if it is still the
        current one, a newer flash may have replaced it). ``keep_persisted_calib``: a newer flash takes the coefficients in the
        entry data over, they are not dropped here."""
        current = self.session
        if current is None or (session is not None and session is not current):
            return
        current.stop_timer()
        task = current.verify_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()  # a check that is still running must not work on, or clear the marker of, a newer flash
        current.clear_carry(keep_persisted_calib)
        self.session = None

    def clear_verify_marker(self) -> None:
        """Drop the persisted post-flash marker, whatever session (if any) wrote it."""
        entry = self.entry
        if self.entry_alive and CONF_VERIFY_PENDING in entry.data:
            data = {k: v for k, v in entry.data.items() if k != CONF_VERIFY_PENDING}
            self.hass.config_entries.async_update_entry(entry, data=data)

    # -- the quiet period (one field for the reboot, the flash and everything else that restarts the sensor) ----------
    def start_quiet(self, seconds: float) -> None:
        self.quiet_until = asyncio.get_running_loop().time() + seconds

    def quiet_left(self) -> float:
        return max(0.0, self.quiet_until - asyncio.get_running_loop().time())

    async def wait_quiet(self) -> float:
        """Wait out what is left of the quiet period, at most POST_FLASH_QUIET (never refuse: the sensor is only rebooting).
        Returns the seconds waited."""
        wait = min(self.quiet_left(), POST_FLASH_QUIET)
        if wait > 0:
            _LOGGER.debug("%s: waiting %.0f s for the sensor to finish rebooting", self.name, wait)
            await asyncio.sleep(wait)
        return wait

    # -- the coefficients carried across the boundary, kept in the entry data (not secret) ------------------------
    def persist_carry_calib(self, data: dict[str, Any]) -> None:
        if self.entry_alive and self.entry.data.get(CONF_CARRY_CALIB) != data:
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_CARRY_CALIB: data})

    def drop_persisted_calib(self) -> None:
        """Drop what the entry data keeps for the boundary: the coefficients, the tick step and the comfort parameters."""
        kept = (CONF_CARRY_CALIB, CONF_CARRY_STEP, CONF_CARRY_COMFORT)
        if self.entry_alive and any(k in self.entry.data for k in kept):
            data = {k: v for k, v in self.entry.data.items() if k not in kept}
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    def persist_carry_step(self, step: int) -> None:
        if self.entry_alive and self.entry.data.get(CONF_CARRY_STEP) != step:
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_CARRY_STEP: step})

    def persist_carry_comfort(self, params: bytes) -> None:
        if self.entry_alive and self.entry.data.get(CONF_CARRY_COMFORT) != params.hex():
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_CARRY_COMFORT: params.hex()}
            )

    def _persisted_comfort(self) -> bytes | None:
        value = self.entry.data.get(CONF_CARRY_COMFORT)
        try:
            params = bytes.fromhex(value) if isinstance(value, str) else None
        except ValueError:
            return None
        return params if params is not None and len(params) == comfortmod.LEN else None

    def comfort_not_carried(self, params: bytes | None = None) -> None:
        """The comfort parameters kept for the boundary were not written back (the sensor refused them, or the window is over):
        a repair issue names the lost limits; the parameters themselves are not offered again (set them with TelinkMiFlasher)."""
        params = params or self._persisted_comfort()
        _LOGGER.warning("%s: the comfort parameters could not be carried over the flash", self.name)
        if params is not None:
            t_lo, t_hi, h_lo, h_hi = comfortmod.limits(params)
            self._issue("comfort_not_carried", temp_low=t_lo, temp_high=t_hi, humi_low=h_lo, humi_high=h_hi)

    def _persisted_step(self) -> int | None:
        step = self.entry.data.get(CONF_CARRY_STEP)
        valid = isinstance(step, int) and not isinstance(step, bool) and clockmod.MIN_STEP <= step <= clockmod.MAX_STEP
        return step if valid else None

    def calibration_not_carried(self, coef: calibmod.Coef | None = None, writable: bool = True) -> None:
        """The coefficients kept for the boundary were never written (the window is over): a repair issue that names the lost
        offsets. While the sensor can take them (``writable``) the issue is fixable: Submit writes them, and they stay in the
        entry (not secret) until that worked, an offset is set by hand or the issue is ignored."""
        _LOGGER.warning("%s: the calibration could not be carried over the flash", self.name)
        coef = coef or calibmod.load(self.entry.data.get(CONF_CARRY_CALIB))
        self.drop_persisted_calib()
        if coef is None:
            self._issue("calibration_not_carried", temperature="?", humidity="?")
            return
        keep = writable and self.entry_alive
        if keep and self.entry.data.get(CONF_LOST_CALIB) != calibmod.dump(coef):
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_LOST_CALIB: calibmod.dump(coef)}
            )
        self._issue(
            "calibration_not_carried",
            fixable=keep,
            text="calibration_not_carried_fixable" if keep else None,
            **self.lost_offsets(coef),
        )

    def calibration_old_firmware(self, snap: dict[str, Any], new_version: int | None) -> None:
        """A flash from 4.2-4.6 to 4.7 or later: the offsets those versions keep in the configuration block are gone (the new
        firmware keeps its calibration elsewhere and nothing writes the old values there): a repair issue names them."""
        old = cfgmod.block_offsets(_snapshot_block(snap))
        if old is None or new_version is None or new_version < cfgmod.BLOCK_OFFSETS_BELOW:
            return
        _LOGGER.warning("%s: the flash dropped the temperature/humidity offsets the old firmware kept", self.name)
        self._issue(
            "calibration_not_carried",
            text="calibration_not_carried_old_firmware"
            if new_version >= calibmod.MIN_VERSION
            else "calibration_not_carried_old_firmware_47",
            temperature=f"{old[0]:+.1f}",
            humidity=f"{old[1]:+.1f}",
        )

    @staticmethod
    def lost_offsets(coef: calibmod.Coef) -> dict[str, str]:
        """The lost offsets as the numbers of the offset entities (a chip type without a factory table: unknown)."""
        if coef.temp_offset is None or coef.humi_offset is None:
            return {"temperature": "?", "humidity": "?"}
        return {"temperature": f"{coef.temp_offset:+.2f}", "humidity": f"{coef.humi_offset:+.2f}"}

    @property
    def lost_calibration(self) -> calibmod.Coef | None:
        return calibmod.load(self.entry.data.get(CONF_LOST_CALIB))

    def clear_calibration_issue(self) -> None:
        """The offsets are on the sensor again (written back, carried by a later flash or set by hand), or the user keeps what
        the sensor has: the issue goes and the saved coefficients with it."""
        self._clear_issue("calibration_not_carried")
        if self.entry_alive and CONF_LOST_CALIB in self.entry.data:
            data = {k: v for k, v in self.entry.data.items() if k != CONF_LOST_CALIB}
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def async_write_lost_calibration(self) -> None:
        """The repair flow: write the saved coefficients back (same checks as after a flash: chip type, the sensor's reply)."""
        coef = self.lost_calibration
        if coef is None:
            raise ha_error("nothing_to_restore")
        work = _CarryWork(key=None, flag=False, calib=coef, changes={})
        async with self._session() as client:
            cfgmod.require_verified(await read_cfg_raw(client))
            await self._carry_calib_step(client, coef, work)
        if not work.calib_done:
            raise ha_error("calibration_not_written", name=self.name)
        self.clear_calibration_issue()

    def forget_pending_key(self) -> None:
        """The flash did not change the firmware: nobody needs to carry a key any more."""
        self.clear_carry()
        self._drop_pending()

    def clear_carry(self) -> None:
        if self.session is not None:
            self.session.clear_carry()
        self.drop_persisted_calib()  # also when no session is left (a restart in the window): the entry data is the carrier

    async def prepare_carry(self, client: Any, raw: bytes, target: int | None) -> None:
        """In the connection of a flash, after the snapshot: if the flash crosses the 5.7/5.8 EEPROM rewrite (``target`` None: the
        new version is unknown, so it may) and encryption is on, read the key now, because the new firmware starts with a new
        random one. It only lives in memory until the post-flash check has written it back."""
        session = self.session or self.open_session()
        if not session.inherited:
            session.clear_carry()  # an inherited carry (from an unconfirmed flash) is what the sensor no longer holds
        old = cfgmod.version_of(raw)
        if target is not None and not cfgmod.crosses_eep_boundary(old, target):
            return
        if target is None:
            _LOGGER.info(
                "%s: the flash may cross the EEPROM rewrite of firmware 5.8, settings and key are carried over",
                self.name,
            )
        else:
            _LOGGER.info(
                "%s: this flash crosses the EEPROM rewrite of firmware 5.8, settings and encryption key are carried over",
                self.name,
            )
        await self._carry_calib_read(client, raw, session)
        await self._carry_step_read(client, session)
        await self._carry_comfort_read(client, raw, session)
        if not cfgmod.is_verified(raw) or cfgmod.get(raw, "adv_crypto") != 1:
            return
        session.carry_active = True
        snap = self.snapshot
        if snap:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_SNAPSHOT: {**snap, "pending_key": True}}
            )
        try:
            session.set_carry_key(await require_stored_key(client))
        except HomeAssistantError, OtaError:
            _LOGGER.warning("%s: the encryption key could not be read before the flash", self.name)

    async def _carry_calib_read(self, client: Any, raw: bytes, session: FlashSession) -> None:
        """Before a flash across the EEPROM rewrite: keep the sensor coefficients in memory if they differ from the factory values
        (the rewrite resets them). Non-fatal; the raw bytes are never logged above DEBUG."""
        if not cfgmod.is_verified(raw) or (cfgmod.version_of(raw) or 0) < calibmod.MIN_VERSION:
            return
        try:
            coef = calibmod.parse(await send_command(client, b"\x25", 0x25, timeout=CALIB_TIMEOUT))
        except (OtaError, calibmod.CalibError) as err:
            _LOGGER.warning("%s: the sensor coefficients could not be read before the flash: %s", self.name, err)
            return
        if coef.known:
            custom = bool(coef.temp_offset or coef.humi_offset)
        else:
            custom = bool(coef.tz or coef.hz)  # chip type not in the factory table: any non-zero zero point is kept
        if custom:
            session.set_carry_calib(coef)
            _LOGGER.info("%s: the temperature/humidity calibration is carried over the flash", self.name)
        else:
            _LOGGER.debug("%s: the sensor coefficients are the factory values, nothing to carry over", self.name)

    async def _carry_step_read(self, client: Any, session: FlashSession) -> None:
        """Before a flash across the EEPROM rewrite: keep the clock tick step if it is not the nominal one (the rewrite resets it).
        Only on a board with the time-adjust service. Non-fatal: a failed read just means nothing is carried."""
        if servicesmod.has_time_adjust(self.entry) is not True:
            return
        try:
            step = clockmod.parse_step(
                await send_command(client, clockmod.build_step_read(), clockmod.CMD_TADJUST, timeout=CLOCK_TIMEOUT)
            )
        except (OtaError, clockmod.ClockError) as err:
            _LOGGER.debug("%s: the clock tick step could not be read before the flash: %s", self.name, err)
            return
        if step != clockmod.NOMINAL_STEP and clockmod.MIN_STEP <= step <= clockmod.MAX_STEP:
            session.set_carry_step(step)
            _LOGGER.debug("%s: the clock tick step (%s) is carried over the flash", self.name, step)
        else:
            _LOGGER.debug(
                "%s: the clock tick step is nominal or out of range (%s), nothing to carry over", self.name, step
            )

    async def _carry_comfort_read(self, client: Any, raw: bytes, session: FlashSession) -> None:
        """Before a flash across the EEPROM rewrite: keep the comfort parameters (command 0x20) if they are not the defaults (the
        rewrite resets them). Not on a board without a screen or a version below ``comfortmod.MIN_VERSION``. Non-fatal: a failed
        read, or an answer without parameters, just means nothing is carried."""
        if (
            not cfgmod.is_verified(raw)
            or (cfgmod.version_of(raw) or 0) < comfortmod.MIN_VERSION
            or servicesmod.has_screen(self.entry) is False
        ):
            return
        try:
            params = comfortmod.parse(
                await send_command(client, comfortmod.build_read(), comfortmod.CMD_COMFORT, timeout=CLOCK_TIMEOUT)
            )
        except (OtaError, comfortmod.ComfortError) as err:
            _LOGGER.debug("%s: the comfort parameters could not be read before the flash: %s", self.name, err)
            return
        if params != comfortmod.DEFAULT:
            session.set_carry_comfort(params)
            _LOGGER.debug("%s: the comfort parameters are carried over the flash", self.name)
        else:
            _LOGGER.debug("%s: the comfort parameters are the defaults, nothing to carry over", self.name)

    async def _read_calib(self, client: Any, raw: bytes) -> None:
        """Read the sensor coefficients in the connection we have anyway (non-fatal: older firmware lacks them)."""
        self.calib = None
        if not cfgmod.is_verified(raw) or (cfgmod.version_of(raw) or 0) < calibmod.MIN_VERSION:
            return
        try:
            self.calib = calibmod.parse(await send_command(client, b"\x25", 0x25, timeout=CALIB_TIMEOUT))
            if (
                self.entry.data.get(CONF_CALIB_KNOWN) != self.calib.known
            ):  # the offset entities depend on it (next setup)
                self.hass.config_entries.async_update_entry(
                    self.entry, data={**self.entry.data, CONF_CALIB_KNOWN: self.calib.known}
                )
        except (OtaError, calibmod.CalibError) as err:
            _LOGGER.debug("%s: no sensor coefficients: %s", self.name, err)

    async def _read_services(self, client: Any, raw: bytes) -> None:
        """Read the services bitmap (command 0x00) in the connection we have anyway, once per firmware version. Non-fatal: a
        sensor that does not answer, or answers short, stays unknown (the clock reply is the fallback, see ``servicesmod.has_time_adjust``)."""
        version = cfgmod.version_of(raw)
        if version is None or version < servicesmod.BITMAP_MIN_VERSION or not self.entry_alive:
            return
        stored = self.entry.data.get(CONF_SERVICES)
        if isinstance(stored, dict) and stored.get("version") == version:
            return
        try:
            request = bytes([servicesmod.CMD_DEV_ID])
            dev = servicesmod.parse(await send_command(client, request, servicesmod.CMD_DEV_ID, timeout=CALIB_TIMEOUT))
        except (OtaError, servicesmod.ServicesError) as err:
            _LOGGER.debug("%s: no services bitmap: %s", self.name, err)
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_SERVICES: {"version": version, "bitmap": dev.services}}
        )  # the clock drift sensor and the display entities of a board not in DISPLAY_BY_HW depend on it (next setup)

    @property
    def auto_clock_sync(self) -> bool:
        return bool(self.entry.options.get(CONF_AUTO_CLOCK_SYNC, True))

    @staticmethod
    def _fmt_last_set(last: int | None) -> str:
        if last is None:
            return "not reported"
        if last == 0:
            return "never"
        return datetime.fromtimestamp(last, UTC).strftime("%H:%M:%S")  # the sensor counts local wall-clock seconds

    async def _sync_clock(self, client: Any, force: bool = False) -> bool:
        """Set the sensor's clock to the local time (what TelinkMiFlasher sends, see clock.py). Without ``force``: on a board that
        reports the last-set time only when the sensor was restarted or never set, when it is more than AUTO_SET_THRESHOLD
        off, or right after the tick step was corrected (the drift measurement needs long windows between sets); on other
        boards when it is more than AUTO_TOLERANCE off. Returns whether a write happened. Raises OtaError/ClockError."""
        sent = dt_util.utcnow()
        reading = clockmod.parse(await send_command(client, b"\x23", 0x23, timeout=CLOCK_TIMEOUT))
        # the host time of the reading: the middle of request and reply is the closest to the moment the sensor read its clock.
        # It is the one reference for the offset and for the drift measurement (a set below uses a fresh time)
        read_time = sent + (dt_util.utcnow() - sent) / 2
        read_at = clockmod.local_epoch(dt_util.as_local(read_time))
        before = reading.current
        diff = before - read_at
        last_text = self._fmt_last_set(reading.last_set)
        has_last_set = reading.last_set is not None
        if (
            self.entry_alive and self.entry.data.get(CONF_CLOCK_LAST_SET) != has_last_set
        ):  # no ``last_set``: no time-adjust service
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_CLOCK_LAST_SET: has_last_set}
            )
        restarted = reading.last_set == 0 and self._last_clock_set is not None
        self.last_clock_read = {
            "at": dt_util.utcnow().isoformat(),
            "sensor_time": before,
            "last_set": reading.last_set,
            "offset_s": diff,
        }
        _LOGGER.debug("%s: clock read: sensor time %s, last set %s, offset %s s", self.name, before, last_text, diff)
        retuned = self.auto_clock_sync and await self.drift.check(client, reading, read_time, self.name)
        if reading.last_set is None:
            due = abs(diff) > clockmod.AUTO_TOLERANCE
        else:
            due = retuned or clockmod.never_set(reading) or abs(diff) > clockmod.AUTO_SET_THRESHOLD
        if not force and not due:
            _LOGGER.debug("%s: clock is %s s off, left alone", self.name, diff)
            return False
        # the sensor clock keeps running: the drift check may have taken seconds (0x24 step write and read-back), so the
        # value to set is taken now, not at the read
        target = clockmod.local_epoch(dt_util.now())
        after = clockmod.parse(
            await send_command(client, clockmod.build_set(target), 0x23, timeout=CLOCK_TIMEOUT)
        ).current
        if abs(after - target) > clockmod.AUTO_TOLERANCE:
            raise clockmod.ClockError(f"the sensor reports {after} after being set to {target}")
        self._last_clock_set = dt_util.utcnow()
        self.last_clock = {"at": self._last_clock_set.isoformat(), "was_off_s": diff, "forced": force}
        _LOGGER.info(
            "%s: clock set (it was %s s off; sensor last set: %s%s)",
            self.name,
            diff,
            last_text,
            "; sensor restarted since the last set" if restarted else "",
        )
        return True

    async def auto_clock(self, client: Any, raw: bytes) -> None:
        """Automatic sync inside a connection that is open anyway: never fatal, only where the layout is verified."""
        if not self.auto_clock_sync or not cfgmod.is_verified(raw):
            return
        try:
            await self._sync_clock(client)
        except (OtaError, clockmod.ClockError) as err:
            _LOGGER.debug("%s: automatic clock sync skipped: %s", self.name, err)

    async def async_sync_clock(self) -> None:
        """The "Sync clock" button: always set the time."""
        async with self._session() as client:
            raw = await read_cfg_raw(client)
            cfgmod.require_verified(raw)
            try:
                await self._sync_clock(client, force=True)
            except clockmod.ClockError as err:
                raise ha_error("sensor_error", name=self.name, error=err) from err
        self.set_raw(raw)

    def needs_read(self) -> bool:
        """Whether any settings entity of this entry is enabled. Without one nothing shows the block, so nothing reads it (the
        update entity has its own version read, "Restore settings from before the last flash or reset" works from the stored snapshot)."""
        ent_reg = er.async_get(self.hass)
        keep = {f"{self.address}_{key}" for key in ("firmware", "restore_config", "refresh_config")}
        return any(
            e.disabled_by is None and e.unique_id not in keep
            for e in er.async_entries_for_config_entry(ent_reg, self.entry.entry_id)
        )

    async def async_first_read(self, delay: float = 0.0) -> None:
        """Background read after setup: authenticated, under the shared lock like every connection. A failure leaves the
        settings entities unavailable and is retried after FIRST_READ_RETRY; after that the update entity's version read (every 3 days by default, or the
        Refresh button) fills them in."""
        if delay:
            await asyncio.sleep(delay)
        for wait in (*FIRST_READ_RETRY, None):
            if self.raw is not None or not self.needs_read():
                return
            try:
                await self.async_initial_read()
                return
            except PairingRequiredError as err:
                if not isinstance(err, SilentLinkError):
                    # a PIN will not go away by itself: no retry loop of Bluetooth connections
                    self.pairing_lost(err)
                    return
                _LOGGER.debug("%s: first read failed: %s", self.name, err)
                if wait is None:
                    self.mark_unreachable(err)
                    return
                self._count_proxy_missing(err)
                await asyncio.sleep(wait)
            except (OtaError, HomeAssistantError) as err:
                _LOGGER.debug("%s: first read failed: %s", self.name, err)
                if wait is None:
                    self.mark_unreachable(err)
                    return
                self._count_proxy_missing(err)
                await asyncio.sleep(wait)

    def mark_unreachable(self, err: BaseException, logged: bool = False) -> None:
        """A read failed. Home Assistant's rule for unavailability: log it once (INFO), not on every failed attempt, and log
        again when the sensor is back (set_raw). ``logged``: the caller has already logged the reason."""
        self._count_proxy_missing(err)
        if self._unreachable:
            return
        self._unreachable = True
        if not logged:
            _LOGGER.info("%s is unavailable: %s", self.name, err)

    def _count_proxy_missing(self, err: BaseException) -> None:
        """A PIN sensor whose paired proxy does not see it: after PROXY_MISSING_READS failed reads in a row a repair issue
        points at Reconfigure (which pairs through another proxy). Any other outcome of a read restarts the count."""
        if getattr(err, "translation_key", None) != "paired_proxy_does_not_see_sensor":
            self._proxy_missing_reads = 0
            return
        self._proxy_missing_reads += 1
        if self._proxy_missing_reads >= PROXY_MISSING_READS:
            placeholders = getattr(err, "translation_placeholders", None) or {}
            self._issue("pin_proxy_missing", proxy=str(placeholders.get("proxy", "")))

    def pairing_lost(self, err: Exception) -> None:
        """A read was refused for want of pairing. A bonded sensor was already paired again with its stored PIN by the
        connection helper if that was possible. Never an unhandled exception: a log line, a repair issue or a reauth flow,
        and the entities stay unavailable until a read works."""
        if isinstance(err, SilentLinkError):  # one silent probe: the bond was not touched, nothing to repair yet
            _LOGGER.info("%s: %s", self.name, err)
            self.mark_unreachable(err, logged=True)
            return
        _LOGGER.warning("%s: %s", self.name, err)
        self.mark_unreachable(err, logged=True)
        if not self.entry.data.get(CONF_PIN_BONDED):
            self._issue("pin_set")
        elif isinstance(self.entry.data.get(CONF_PIN), int):
            self._issue("pin_bond_lost")  # pairing again with the stored PIN did not help
        # else: no PIN is stored; the connection helper started a reauth flow that asks for it

    async def async_initial_read(self) -> None:
        """Authenticate and read the block (setup). Raises HomeAssistantError/OtaError when that is not possible."""
        await self.wait_quiet()
        async with get_shared(self.hass).lock, async_connected(self.hass, self.address, self.name) as client:
            raw = await read_cfg_raw(client)
            await self._read_calib(client, raw)
            await self._read_services(client, raw)
            await self.auto_clock(client, raw)
        self.set_raw(raw)

    async def async_refresh(self) -> None:
        """Read the block now (button)."""
        shared = get_shared(self.hass)
        if shared.flashing:
            raise ha_error("flash_running")
        await self.wait_quiet()
        try:
            async with shared.lock, async_connected(self.hass, self.address, self.name) as client:
                raw = await read_cfg_raw(client)
                await self._read_calib(client, raw)
                await self._read_services(client, raw)
                await self.auto_clock(client, raw)
        except PairingRequiredError as err:
            self.pairing_lost(err)
            raise ota_error(self.name, err) from err
        except OtaError as err:
            self.mark_unreachable(err)
            raise ota_error(self.name, err) from err
        except HomeAssistantError as err:  # not connectable
            self.mark_unreachable(err)
            raise
        self.set_raw(raw)

    # -- writing -------------------------------------------------------
    async def async_request(self, changes: dict[str, int]) -> None:
        """Queue changes; all that arrive within BATCH_WINDOW are written over one connection.

        Returns once the batch was written and read back, raising HomeAssistantError if it failed."""
        if get_shared(self.hass).flashing:
            raise ha_error("flash_running")
        self._pending.update(changes)
        self.async_notify()
        if self._writing and self._flush is not None:
            # a batch is on the wire already and cannot take these changes: let it finish (its result belongs to its own
            # callers), then they go out in the next batch
            try:
                await self._await_flush()
            except Exception:  # noqa: BLE001 - reported to the callers of that batch
                pass
        if self._pending and (self._flush is None or self._flush.done()):
            self._flush = self.entry.async_create_background_task(
                self.hass, self._flush_batch(), "pvvx_ota batch write"
            )
            self._flush.add_done_callback(self._flush_done)
        if self._flush is not None:
            await self._await_flush()

    async def _await_flush(self) -> None:
        """Wait for the batch task. The entry cancels its background tasks on unload: a caller whose batch was cancelled that
        way (not the caller itself) gets the same error as one whose batch woke after ``async_close``: nothing was written."""
        flush = self._flush
        assert flush is not None
        try:
            await asyncio.shield(flush)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if flush.cancelled() and self._closed and (task is None or not task.cancelling()):
                _LOGGER.debug("%s: entry unloaded, the waiting batch was dropped", self.name)
                raise self._unloaded_error() from None
            raise

    def _unloaded_error(self) -> HomeAssistantError:
        return ha_error("setting_not_written_unloaded", name=self.name)

    def _flush_done(self, task: asyncio.Task[None]) -> None:
        """Retrieve the flush task's exception: when every caller waiting for it was cancelled (a service call that timed
        out), nobody else would, and asyncio logs "Task exception was never retrieved". Callers still waiting get it raised."""
        if not task.cancelled() and (err := task.exception()) is not None:
            _LOGGER.debug("%s: batched write failed: %s", self.name, err)

    async def _flush_batch(self) -> None:
        await asyncio.sleep(BATCH_WINDOW)
        await self.wait_quiet()  # more changes may join the batch meanwhile
        changes, self._pending = self._pending, {}
        if self._closed or not self.entry_alive:
            _LOGGER.debug("%s: entry unloaded or removed, %d pending change(s) dropped", self.name, len(changes))
            raise self._unloaded_error()
        self._writing = True
        try:
            await self._write(changes)
        finally:
            self._writing = False
            self.async_notify()  # drop the optimistic values: show what the sensor really has

    async def _write(self, changes: dict[str, int]) -> None:
        shared = get_shared(self.hass)
        async with shared.lock:
            if shared.flashing:
                raise ha_error("flash_running")
            try:
                async with async_connected(self.hass, self.address, self.name) as client:
                    # always start from a fresh read: the sensor may have been changed elsewhere meanwhile
                    raw = await read_cfg_raw(client)
                    payload = cfgmod.apply(raw, changes, parse_cfg(raw)[1], screen=servicesmod.has_screen(self.entry))
                    if payload == raw[2:]:
                        self.set_raw(raw)
                        return
                    _LOGGER.debug("%s: writing %s -> %s", self.name, raw[2:].hex(), payload.hex())
                    echoed = await write_cfg(client, payload)
            except (OtaError, cfgmod.ConfigError) as err:
                raise ota_error(self.name, err) from err
        self._check_written(echoed, payload, changes)

    def _check_written(self, echoed: bytes, payload: bytes, changes: dict[str, int]) -> None:
        """Take the block the sensor echoed after a write; raise when it holds other values than requested."""
        self.set_raw(echoed)
        if "adv_type" in changes and cfgmod.get(echoed, "adv_type") != 3:
            self._issue("adv_type_changed")
        stored = {k: cfgmod.get(echoed, k) for k in changes}
        if stored != changes:
            # test_config() in the firmware clamps some values
            raise ha_error("value_mismatch", name=self.name, stored=stored, requested=changes)
        if echoed[2:] != payload:
            _LOGGER.warning("%s: sensor reports %s after writing %s", self.name, echoed[2:].hex(), payload.hex())

    async def async_restore(self) -> None:
        """Write the pre-flash settings back (button; only the fields exposed here)."""
        snap = self.snapshot
        if not snap or not self.can_restore:
            raise ha_error("nothing_to_restore")
        changes = {k: v for k, v in self._restorable(snap).items() if self.value(k) != v}
        if changes:
            await self.async_request(changes)
        await self._restore_encryption(
            snap
        )  # the flag only, and only when it was on; a failure is its own repair issue
        if self._matches_snapshot(self.raw):
            self._clear_issue("reset_defaults")  # only when the read-back shows the old settings again
        self._update_settings_issue()
        if not self.can_restore:
            self._settle()  # restored, and the read-back shows it

    # -- after a flash --------------------------------------------------
    async def async_after_flash(self) -> None:
        """Called once the post-flash version check succeeded: bring BTHome encryption back, flag differing settings."""
        snap = self.snapshot
        raw = self.raw
        if (
            snap
            and self.entry.data.get(CONF_PIN_BONDED)
            and cfgmod.crosses_eep_boundary(snap.get("version"), cfgmod.version_of(raw or b""))
        ):
            # the 5.7/5.8 EEPROM rewrite erased the PIN: only the user may set it again (PINs never pass through tools)
            _LOGGER.warning("%s: the flash erased the sensor's PIN; set it again with pvvx_ota.set_pin", self.name)
            self._issue("pin_erased_after_flash")
        if raw is not None and len(raw) >= cfgmod.MIN_LEN and not cfgmod.is_verified(raw):
            # a layout nobody compared: no key, flag or setting is touched or checked (the block's bytes are unknown)
            version = fmt_version(cfgmod.version_of(raw)) or "?"
            _LOGGER.warning(
                "%s: the flash ended on firmware V%s, which this integration has not verified", self.name, version
            )
            self._issue("firmware_unverified", version=version)
            self.clear_carry()
            self._drop_pending()
            return
        if not snap:
            return
        self.calibration_old_firmware(snap, cfgmod.version_of(raw or b""))
        try:
            if cfgmod.crosses_eep_boundary(snap.get("version"), cfgmod.version_of(self.raw or b"")):
                await self._carry_over(snap)  # the flag alone would use the new random key: never the flag-only restore
                return
            if self.entry.options.get(CONF_AUTO_RESTORE_ENCRYPTION, True):
                await self._restore_encryption(snap, clock=True)
            self._update_settings_issue()
        finally:
            self.clear_carry()
            self._drop_pending()

    async def _carry_over(self, snap: dict[str, Any]) -> None:
        """After a flash across the 5.7/5.8 EEPROM rewrite the sensor starts with defaults and a new random key: write the key,
        the sensor coefficients and the settings back, in one connection (``_carry_attempt``) that ends with the clock set. Without the
        key (not read, or lost with a restart) encryption stays off and a repair issue says so. The key is written whether or not
        the option "switch encryption back on" is on; the option only decides about the flag. The coefficients come from the
        session or, after a restart in the window, from the entry data."""
        session = self.session
        calib = session.take_carry_calib() if session is not None else None
        if calib is None:
            calib = calibmod.load(self.entry.data.get(CONF_CARRY_CALIB))
        step = session.take_carry_step() if session is not None else None
        if step is None:
            step = self._persisted_step()
        comfort = session.take_carry_comfort() if session is not None else None
        if comfort is None:
            comfort = self._persisted_comfort()
        crypto = bool(snap.get("crypto")) and cfgmod.get(self.raw or b"", "adv_crypto") == 0
        work = _CarryWork(
            key=session.carry_key if crypto and session is not None else None,  # kept until the write-back is confirmed
            flag=bool(self.entry.options.get(CONF_AUTO_RESTORE_ENCRYPTION, True)),
            calib=calib,
            changes={k: v for k, v in self._restorable(snap).items() if self.value(k) != v},
            step=step,
            block=_snapshot_block(snap),
            comfort=comfort,
        )
        await self._carry_retried(work)
        if crypto:
            if work.key_done:
                self._clear_issue("encryption_key_replaced")
                _LOGGER.info(
                    "%s: BTHome encryption and its key carried over the firmware flash"
                    if work.flag
                    else "%s: the encryption key was carried over the firmware flash; encryption stays off (option)",
                    self.name,
                )
            elif work.key_accepted:
                # the sensor holds the right key, only the flag is off: the flag-only restore is still possible
                _LOGGER.warning(
                    "%s: the encryption key was carried over but encryption could not be switched on", self.name
                )
                self._issue("encryption_restore_failed")
            else:
                _LOGGER.warning("%s: the flash replaced the encryption key and it was not carried over", self.name)
                self._issue("encryption_key_replaced")
        if calib is not None:
            if work.calib_done:
                self.clear_calibration_issue()
            else:
                self.calibration_not_carried(calib, writable=not work.calib_lost)
        if comfort is not None:
            if work.comfort_done:
                self._clear_issue("comfort_not_carried")
            else:
                self.comfort_not_carried(comfort)
        if not work.settings_done:
            _LOGGER.warning("%s: settings could not be carried over the flash", self.name)
        if self._matches_snapshot(self.raw):
            self._clear_issue("reset_defaults")
        self._update_settings_issue()

    async def _carry_retried(self, work: _CarryWork) -> None:
        """Up to ``1 + len(KEY_WRITEBACK_RETRY)`` connections, with a wait before each retry, until nothing is left to do. What a
        connection finished stays finished; the key stays in the session meanwhile."""
        for attempt in range(len(KEY_WRITEBACK_RETRY) + 1):
            if attempt:
                await asyncio.sleep(KEY_WRITEBACK_RETRY[attempt - 1])
            await self._carry_attempt(work)
            if work.finished:
                return

    async def _carry_attempt(self, work: _CarryWork) -> None:
        """One connection for all of the post-flash work: key (and flag), coefficients, settings, then the clock. A step that fails
        does not stop the next one. Never raises, never logs the key."""
        raw: bytes | None = None
        try:
            async with self._session(wait_for_flash=True) as client:
                raw = await read_cfg_raw(client)
                if work.key is not None and not work.key_done:
                    raw = await self._carry_key_step(client, raw, work)
                if work.calib is not None and not work.calib_done:
                    await self._carry_calib_step(client, work.calib, work)
                if not work.settings_done:
                    raw = await self._carry_settings_step(client, raw, work)
                if work.comfort is not None and not (work.comfort_done or work.comfort_lost):
                    await self._carry_comfort_step(client, work)
                if work.step is not None and not work.step_done:
                    await self._carry_step_step(client, work)  # before the clock is set
                await self._read_services(client, raw)  # the firmware version changed: the bitmap is read again
                await self.auto_clock(client, raw)  # the last step of the post-flash work
        except (HomeAssistantError, OtaError, cfgmod.ConfigError) as err:
            _LOGGER.warning("%s: the post-flash work could not use the connection: %s", self.name, err)
        if raw is not None:
            self.set_raw(raw)

    async def _carry_key_step(self, client: Any, raw: bytes, work: _CarryWork) -> bytes:
        """Write the carried key (read back when the reply is lost), then the flag when the option wants it."""
        assert work.key is not None
        try:
            await write_key_checked(client, work.key, self.name)
            work.key_accepted = True
            if work.flag and not cfgmod.get(raw, "adv_crypto"):
                payload = cfgmod.apply(raw, {"adv_crypto": 1}, parse_cfg(raw)[1], frozenset({"adv_crypto"}))
                raw = await write_cfg(client, payload)
            if work.flag and cfgmod.get(raw, "adv_crypto") != 1:
                raise ha_error("encryption_not_switched_on", name=self.name)
        except (HomeAssistantError, OtaError, cfgmod.ConfigError) as err:
            _LOGGER.warning("%s: could not write the encryption key back: %s", self.name, err)
            return raw
        work.key_done = True
        self._clear_issue("encryption_restore_failed")
        return raw

    async def _carry_calib_step(self, client: Any, coef: calibmod.Coef, work: _CarryWork) -> None:
        """Write the carried coefficients (command 0x25) and compare the sensor's reply."""
        version = cfgmod.version_of(self.raw or b"") or 0
        if version < calibmod.MIN_VERSION:
            _LOGGER.info(
                "%s: the new firmware (V%s) has no compatible sensor-coefficient command, the calibration is not carried over",
                self.name,
                fmt_version(version),
            )
            work.calib_lost = True  # nothing to retry: the calibration is not carried (the issue says so)
            return
        try:
            current = calibmod.parse(await send_command(client, b"\x25", 0x25, timeout=CALIB_TIMEOUT))
            if current.sensor_type != coef.sensor_type:
                _LOGGER.warning(
                    "%s: the sensor chip type differs after the flash, the calibration is not carried over", self.name
                )
                work.calib_lost = True
                return
            new = calibmod.parse(
                await send_command(client, bytes([calibmod.CMD_CFS]) + coef.raw, 0x25, timeout=CALIB_TIMEOUT)
            )
        except (OtaError, calibmod.CalibError) as err:
            _LOGGER.warning("%s: the calibration could not be written back after the flash: %s", self.name, err)
            return
        self.calib = new
        self.async_notify()
        if new.raw == coef.raw:
            work.calib_done = True
            _LOGGER.info("%s: the temperature/humidity calibration was carried over the flash", self.name)
        else:
            _LOGGER.warning("%s: the sensor did not keep the calibration coefficients after the flash", self.name)
            work.calib_lost = True  # a sensor that ignores the write will ignore it again

    async def _carry_step_step(self, client: Any, work: _CarryWork) -> None:
        """Write the carried clock tick step (command 0x24) and compare the sensor's reply. No repair issue: the next drift
        measurement corrects a wrong step anyway."""
        assert work.step is not None
        try:
            stored = clockmod.parse_step(
                await send_command(
                    client, clockmod.build_step_write(work.step), clockmod.CMD_TADJUST, timeout=CLOCK_TIMEOUT
                )
            )
        except (OtaError, clockmod.ClockError) as err:
            _LOGGER.warning("%s: the clock tick step could not be written back after the flash: %s", self.name, err)
            return  # the connection may be repeated for other work: the step goes along
        work.step_done = True
        if stored == work.step:
            _LOGGER.info("%s: tick step carried over: %s", self.name, work.step)
        else:
            _LOGGER.warning(
                "%s: the sensor did not keep the clock tick step after the flash (wrote %s, it reports %s)",
                self.name,
                work.step,
                stored,
            )

    async def _carry_comfort_step(self, client: Any, work: _CarryWork) -> None:
        """Write the carried comfort parameters (command 0x20, exactly 8 bytes) and compare the sensor's reply, which is what it
        holds now. A connection that fails is tried again with the rest; a sensor that answers without parameters or reports
        other values is not asked again."""
        assert work.comfort is not None
        try:
            stored = comfortmod.parse(
                await send_command(
                    client, comfortmod.build_write(work.comfort), comfortmod.CMD_COMFORT, timeout=CLOCK_TIMEOUT
                )
            )
        except OtaError as err:
            _LOGGER.warning("%s: the comfort parameters could not be written back after the flash: %s", self.name, err)
            return
        except comfortmod.ComfortError as err:
            _LOGGER.warning("%s: the comfort parameters are not carried over: %s", self.name, err)
            work.comfort_lost = True
            return
        if stored == work.comfort:
            work.comfort_done = True
            _LOGGER.info("%s: the comfort parameters were carried over the flash", self.name)
        else:
            _LOGGER.warning("%s: the sensor did not keep the comfort parameters after the flash", self.name)
            work.comfort_lost = True

    async def _carry_settings_step(self, client: Any, raw: bytes, work: _CarryWork) -> bytes:
        """Write the settings from before the flash back: every byte of the old block whose meaning both firmware versions share
        (``carry_block``; not for a snapshot without the block or an unverified version), then the exposed settings on top."""
        echoed = raw
        try:
            base = raw
            if work.block is not None:
                try:
                    base = raw[:2] + cfgmod.carry_block(work.block, raw)
                except cfgmod.ConfigError as err:
                    _LOGGER.debug("%s: the whole block is not carried over: %s", self.name, err)
            changes = {k: v for k, v in work.changes.items() if cfgmod.get(base, k) != v}
            payload = cfgmod.apply(base, changes, parse_cfg(raw)[1], screen=servicesmod.has_screen(self.entry))
            if payload == raw[2:]:
                work.settings_done = True
                return raw
            _LOGGER.debug("%s: writing %s -> %s", self.name, raw[2:].hex(), payload.hex())
            echoed = await write_cfg(client, payload)
            work.settings_done = True  # a refusal or a clamped value below is not worth another attempt
            self._check_written(echoed, payload, changes)
            return echoed
        except cfgmod.ConfigError as err:
            work.settings_done = True
            _LOGGER.warning("%s: settings could not be carried over the flash: %s", self.name, err)
        except (HomeAssistantError, OtaError) as err:
            _LOGGER.warning("%s: settings could not be carried over the flash: %s", self.name, err)
        return echoed

    def _update_settings_issue(self) -> None:
        """Other settings are never re-applied automatically: a repair issue points at the Restore button.
        This is also the first comparison after a flash: matching settles the snapshot, a difference keeps it for Restore."""
        if self._fields_differ():
            self._issue("settings_differ_after_flash")
        else:
            self._clear_issue("settings_differ_after_flash")
        self._first_comparison()

    def _first_comparison(self) -> None:
        snap = self.snapshot
        if not snap or self.settled:
            return
        raw = self.raw
        if raw is None or not cfgmod.is_verified(raw):
            return
        if self.can_restore and not self._nothing_to_ignore():
            self._set_snapshot_flags(compared=True)
        else:
            self._settle()

    def _nothing_to_ignore(self) -> bool:
        """The only difference is the encryption flag, which the option "switch encryption back on after a flash" leaves off on
        purpose, and no repair issue is open: nothing would ever settle the snapshot, and Restore would stay available."""
        return (
            not self._fields_differ()
            and not self.entry.options.get(CONF_AUTO_RESTORE_ENCRYPTION, True)
            and not self._issue_open("settings_differ_after_flash")
            and not self._issue_open("reset_defaults")
        )

    async def _restore_encryption(self, snap: dict[str, Any], clock: bool = False) -> None:
        """If encryption was on in the snapshot (before a flash or a reset) and is off now, switch it on again WITHOUT writing a key: the key stays
        in the sensor's EEPROM. Verified by the block the sensor reports back. Nothing secret is logged or stored."""
        if not snap.get("crypto") or self._issue_open("encryption_key_replaced"):
            return  # it was off (or unknown), or the key on the sensor is not BTHome's: leave it alone
        raw = self.raw
        if raw is None or not cfgmod.is_verified(raw):
            return
        if cfgmod.get(raw, "adv_crypto"):
            self._clear_issue("encryption_restore_failed")
            return
        try:
            async with self._session() as client:
                raw = await read_cfg_raw(client)  # fresh block
                hw = parse_cfg(raw)[1]
                if cfgmod.get(raw, "adv_crypto"):
                    echoed = raw
                else:
                    payload = cfgmod.apply(raw, {"adv_crypto": 1}, hw, frozenset({"adv_crypto"}))
                    await require_stored_key(client)
                    echoed = await write_cfg(client, payload)
                if clock:
                    await self.auto_clock(client, echoed)  # the last step of the post-flash work
            if cfgmod.get(echoed, "adv_crypto") != 1:
                raise ha_error("encryption_not_switched_on", name=self.name)
        except (HomeAssistantError, OtaError, cfgmod.ConfigError) as err:
            _LOGGER.warning("%s: could not switch encryption back on: %s", self.name, err)
            self._issue("encryption_restore_failed")
            return
        self.set_raw(echoed)
        self._clear_issue("encryption_restore_failed")
        _LOGGER.info("%s: BTHome encryption switched back on (the key stayed on the sensor)", self.name)

    # -- dangerous operations (each behind its own guard in the caller) -----
    def _issue(self, key: str, fixable: bool = False, text: str | None = None, **placeholders: str) -> None:
        """``key`` names the issue (id = key + entry id); ``text`` selects another translation key for it. A fixable issue's
        text has only a fix flow (hassfest), so an issue that is fixable only sometimes needs a second one."""
        if not self.entry_alive:  # nothing would ever delete an issue of a removed entry
            _LOGGER.debug("%s: entry is gone, issue %s not created", self.name, key)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{key}_{self.entry.entry_id}",
            data={"entry_id": self.entry.entry_id},
            is_fixable=fixable,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=text or key,
            translation_placeholders={"name": self.name, **placeholders},
        )

    def flash_failed(self, err: str, reason: str | None = None, **placeholders: str) -> None:
        """One repair issue per sensor (id = MAC); a repeated failure updates it, the next success clears it. ``reason``
        (timeout, link_lost, slow_link, unverified, connect, download, wrong_version) selects a fully translated text, with
        ``placeholders`` besides the name; without it ``err`` is shown."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"flash_failed_{self.address}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="flash_failed" if reason is None else f"flash_failed_{reason}",
            translation_placeholders={"name": self.name, **placeholders}
            if reason
            else {"name": self.name, "error": err},
        )

    def flash_succeeded(self) -> None:
        """Also called when a version read shows the latest firmware (flashed with another tool)."""
        ir.async_delete_issue(self.hass, DOMAIN, f"flash_failed_{self.address}")
        self._clear_issue("flash_unconfirmed")

    def flash_unconfirmed_open(self) -> bool:
        return self._issue_open("flash_unconfirmed")

    def restore_verify_marker(self, marker: dict[str, Any]) -> None:
        """Write a marker that was read before (a flash that took an unconfirmed one over failed early)."""
        if self.entry_alive:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_VERIFY_PENDING: marker}
            )

    def flash_unconfirmed_cleared(self) -> None:
        self._clear_issue("flash_unconfirmed")

    def flash_unconfirmed(self) -> None:
        """The image was sent but the new version could not be read back: it is not known whether the flash was applied."""
        self._issue("flash_unconfirmed")

    # -- encryption_changed: cleared by the first BTHome reading afterwards ------------------
    def _issue_open(self, key: str) -> bool:
        found = ir.async_get(self.hass).async_get_issue(DOMAIN, f"{key}_{self.entry.entry_id}")
        return found is not None and found.active

    def _encryption_issue_open(self) -> bool:
        return self._issue_open("encryption_changed")

    @callback
    def async_watch_bthome(self) -> None:
        """While encryption_changed is open: the first state of a BTHome entity of this sensor that is not unavailable or
        unknown clears it (that only happens once HA decrypts the sensor's adverts, i.e. the bindkey matches)."""
        self.async_unwatch_bthome()
        if not self._encryption_issue_open():
            return
        ent_reg = er.async_get(self.hass)
        device = find_bthome_device(self.hass, self.address, self.entry.entry_id)
        # only entities that carry measurements: BTHome updates the signal strength even when it cannot decrypt the advert
        ent_ids = (
            [
                e.entity_id
                for e in er.async_entries_for_device(ent_reg, device.id)
                if e.platform == "bthome"
                and e.original_device_class != SensorDeviceClass.SIGNAL_STRENGTH
                and e.entity_category != EntityCategory.DIAGNOSTIC
            ]
            if device is not None
            else []
        )

        @callback
        def seen(event: Event[Any]) -> None:
            new = event.data.get("new_state")
            if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return
            if "old_state" in event.data and event.data["old_state"] is None:
                return  # the entity was just added: a state restored at start or reload, not a reading
            self._clear_issue("encryption_changed")
            self.async_unwatch_bthome()

        @callback
        def registry_changed(event: Event[Any]) -> None:
            """A BTHome entity appeared (the BTHome entry was added again): watch it too."""
            if event.data.get("action") != "create":
                return
            entry = ent_reg.async_get(event.data["entity_id"])
            device = find_bthome_device(self.hass, self.address, self.entry.entry_id)
            if entry and entry.platform == "bthome" and device is not None and entry.device_id == device.id:
                self.async_watch_bthome()

        unsubs = [self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed)]
        if ent_ids:
            unsubs.append(async_track_state_change_event(self.hass, ent_ids, seen))
            unsubs.append(async_track_state_report_event(self.hass, ent_ids, seen))  # same value again: only reported

        def unwatch() -> None:
            for unsub in unsubs:
                unsub()

        self._unwatch = unwatch

    @callback
    def async_unwatch_bthome(self) -> None:
        if self._unwatch is not None:
            self._unwatch()
            self._unwatch = None

    def _clear_issue(self, key: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, f"{key}_{self.entry.entry_id}")

    @asynccontextmanager
    async def _session(self, wait_for_flash: bool = False) -> AsyncIterator[BleakClientWithServiceCache]:
        """Same rules as every write: not while flashing, one operation at a time, translated errors. ``wait_for_flash``: the
        post-flash work of this sensor waits for the shared lock, and so for the flash of another sensor, instead of being refused."""
        shared = get_shared(self.hass)
        if shared.flashing and not wait_for_flash:
            raise ha_error("flash_running")
        async with shared.lock:
            if shared.flashing and not wait_for_flash:
                raise ha_error("flash_running")
            try:
                async with async_connected(self.hass, self.address, self.name) as client:
                    yield client
            except (OtaError, cfgmod.ConfigError) as err:
                raise ota_error(self.name, err) from err

    async def async_set_encryption(
        self, enable: bool, key: str | None = None, keep_key: bool = False
    ) -> dict[str, Any]:
        """Switch encrypted adverts on/off. The key goes out only in the returned dict: never log it,
        never put it in state or attributes. The BTHome config entry is not touched.
        keep_key (with enable, no key): only the flag is set, the key already on the sensor stays; ignored when switching off.
        enable with neither key nor keep_key is refused while encryption is already on (it would replace the working key)."""
        keep_key = keep_key and enable
        if keep_key and key is not None:
            raise validation_error("keep_key_with_key")
        if key is not None and not re.fullmatch(r"[0-9a-fA-F]{32}", key):
            raise validation_error("bad_key")
        if keep_key and self._issue_open("encryption_key_replaced"):
            raise validation_error("keep_key_after_key_replaced")  # the key on the sensor is not the one BTHome has
        async with self._session() as client:
            raw = await read_cfg_raw(client)
            hw = parse_cfg(raw)[1]
            if enable and key is None and not keep_key and cfgmod.get(raw, "adv_crypto"):
                raise validation_error("key_replace_refused")  # a new key would cut the sensor off from BTHome
            # computing the payload first refuses unverified firmware before anything is written
            payload = cfgmod.apply(raw, {"adv_crypto": int(enable)}, hw, frozenset({"adv_crypto"}))
            bindkey = None
            changed = cfgmod.get(raw, "adv_crypto") != int(enable)
            if keep_key:
                await require_stored_key(client)
            elif enable:
                bindkey = bytes.fromhex(key) if key else secrets.token_bytes(16)
                current = await send_command(client, b"\x18", 0x18, log=False)  # read-only: the key now on the sensor
                changed = changed or current[1:17] != bindkey
                await write_key_checked(client, bindkey, self.name, old=bytes(current[1:17]))
            echoed = await write_cfg(client, payload) if payload != raw[2:] else raw
        if cfgmod.get(echoed, "adv_crypto") != int(enable):
            raise ha_error("encryption_not_switched_on" if enable else "encryption_not_switched_off", name=self.name)
        self.set_raw(echoed)
        if enable:
            self._clear_issue("encryption_restore_failed")
            self._clear_issue("encryption_key_replaced")
        if changed:  # nothing to check in BTHome when the sensor already was as requested
            self._issue("encryption_changed")
            self.async_watch_bthome()
        result: dict[str, Any] = {"encryption": enable}
        if keep_key:
            result["note"] = (
                "Encryption switched on with the key already on the sensor; the BTHome entry keeps its key."
            )
        elif bindkey is not None:
            result["bindkey"] = bindkey.hex()
            result["note"] = (
                "Enter this key in Home Assistant's BTHome entry for this sensor; it is not stored anywhere else."
            )
        else:
            result["note"] = "Encryption is off; the BTHome entry must not have a key set any more."
        return result

    async def async_set_pin(self, pin: int) -> dict[str, Any]:
        """Set (1..999999) or clear (0) the PIN. Write only: it is never read back, logged or stored."""
        if not 0 <= pin <= 999999:
            raise validation_error("bad_pin")
        if get_shared(self.hass).flashing:
            raise ha_error("flash_running")
        if pin and not self.entry.data.get(CONF_PIN_BONDED) and not pairing_proxies(self.hass, self.address):
            raise validation_error(
                "pin_no_pairing_proxy"
            )  # no way to pair afterwards: Home Assistant would be locked out
        async with self._session() as client:
            raw = await read_cfg_raw(client)
            cfgmod.require_verified(raw)
            reply = await send_command(client, b"\x70" + pin.to_bytes(4, "little"), 0x70, log=False)
        if len(reply) < 2 or reply[1] == 3:
            raise ha_error("pin_not_stored", name=self.name)
        self._clear_issue("pin_erased_after_flash")
        result: dict[str, Any] = {"pin_set": bool(pin)}
        if not self.entry.data.get(CONF_PIN_BONDED):
            if pin:
                self._issue("pin_set")  # Reconfigure stores the PIN and pairs through a proxy
            else:
                self._clear_issue("pin_set")
        elif pin:
            result["paired"] = await self._pair_after_pin_change(pin)
        else:
            await self._forget_pin_bond()
        return result

    async def _pair_after_pin_change(self, pin: int) -> bool:
        """A new PIN erased the sensor's bonds: keep the new PIN in the entry and pair again through the bonded proxy. If
        that does not work the *pairing lost* issue tells the user to Reconfigure."""
        data = self.entry.data
        self.hass.config_entries.async_update_entry(self.entry, data={**data, CONF_PIN: pin})
        self._clear_issue("pin_set")
        source = data.get(CONF_BONDED_SCANNER)
        ok = False
        if source:
            async with get_shared(self.hass).lock:
                ok = await async_repair(self.hass, self.address, str(source), pin)
            if ok:
                try:
                    await self.async_refresh()  # proves the new bond and clears the issue
                except HomeAssistantError:
                    ok = False
        if not ok:
            self._issue("pin_bond_lost")
        return ok

    async def _forget_pin_bond(self) -> None:
        """The PIN was cleared: the entry is a plain one again and the proxy drops its bond."""
        data = self.entry.data
        source = data.get(CONF_BONDED_SCANNER)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={k: v for k, v in data.items() if k not in (CONF_PIN, CONF_PIN_BONDED, CONF_BONDED_SCANNER)},
        )
        self._clear_issue("pin_set")
        self._clear_issue("pin_bond_lost")
        if source:
            async_forget_bond_later(self.hass, self.address, str(source))

    async def async_reset_defaults(self) -> None:
        """Command 0x56: factory settings of the config block. The settings before are saved first."""
        async with self._session() as client:
            raw = await read_cfg_raw(client)
            cfgmod.require_verified(raw)
            self.set_raw(raw)
            took_snapshot = self.settled
            if (
                took_snapshot
            ):  # an unsettled snapshot (a flash not yet compared or restored) stays: it holds the older settings
                self.take_snapshot()  # the user may bring the old settings back with the restore button
            try:
                echoed = await send_command(client, b"\x56", 0x55)
            except BaseException:
                if took_snapshot:
                    # not known whether the reset was applied (the echo may be lost): the snapshot stays for Restore and counts
                    # as compared, so the next read settles it when nothing differs
                    self._set_snapshot_flags(compared=True)
                raise
        self.set_raw(echoed)
        snap = self.snapshot
        if not self._matches_snapshot(echoed) or (snap and snap.get("crypto") and not cfgmod.get(echoed, "adv_crypto")):
            self._issue("reset_defaults", fixable=True)  # not when the sensor already was at defaults
        self._first_comparison()

    async def async_reboot(self) -> None:
        """Command 0x72: the sensor reboots when the link drops (pvvx "Set Reboot on disconnect"). Settings are kept.

        One short transaction under the shared lock; no reply from the sensor means it did not take the command."""
        async with self._session() as client:
            raw = await read_cfg_raw(client)  # same authentication rules as every other command
            self.set_raw(raw)
            await self.auto_clock(
                client, raw
            )  # the sensor restarts right after this connection and restores its time from its last history record + 5 s: the set only helps if a record follows it
            try:
                await send_command(client, b"\x72", 0x72, timeout=REBOOT_REPLY_TIMEOUT)
            except OtaError as err:
                raise ha_error("reboot_not_confirmed", name=self.name, error=err) from err
        # leaving the session drops the link, which is what makes the sensor reboot
        self.start_quiet(REBOOT_QUIET)
        _LOGGER.info("%s: reboot requested, the sensor restarts when the link drops", self.name)
        self.entry.async_create_background_task(self.hass, self._watch_return(), f"pvvx_ota_reboot_{self.address}")

    async def _watch_return(self) -> None:
        """Log whether the sensor advertises again within REBOOT_WATCH seconds (information only)."""
        start = time.monotonic()
        end = start + REBOOT_WATCH
        while time.monotonic() < end:
            await asyncio.sleep(2)
            info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
            if info is not None and info.time > start:
                _LOGGER.debug(
                    "%s: advertising again %.0f s after the reboot command", self.name, time.monotonic() - start
                )
                return
        _LOGGER.debug("%s: not heard again within %.0f s after the reboot command", self.name, REBOOT_WATCH)

    async def async_set_calibration(self, temp_offset: float | None = None, humi_offset: float | None = None) -> None:
        """Change the temperature and/or humidity offset (read-modify-write of the 12 coefficient bytes: slopes and the
        other zero are written back as read), verified by the sensor's reply."""
        async with self._session() as client:
            raw = await read_cfg_raw(client)
            cfgmod.require_verified(raw)
            try:
                current = calibmod.parse(await send_command(client, b"\x25", 0x25, timeout=CALIB_TIMEOUT))
                request = calibmod.build_write(current, temp_offset, humi_offset)
                new = calibmod.parse(await send_command(client, request, 0x25, timeout=CALIB_TIMEOUT))
            except calibmod.CalibError as err:
                raise ha_error("sensor_error", name=self.name, error=err) from err
        self.calib = new
        self.clear_calibration_issue()  # the offsets were set by hand since
        self.async_notify()
        expected = {"tk": current.tk, "hk": current.hk}
        if temp_offset is not None and new.temp_offset != round(temp_offset, 2):
            raise ha_error("temperature_offset_mismatch", name=self.name, stored=new.temp_offset, requested=temp_offset)
        if humi_offset is not None and new.humi_offset != round(humi_offset, 2):
            raise ha_error("humidity_offset_mismatch", name=self.name, stored=new.humi_offset, requested=humi_offset)
        if (new.tk, new.hk) != (expected["tk"], expected["hk"]):
            raise ha_error("slope_changed", name=self.name)
