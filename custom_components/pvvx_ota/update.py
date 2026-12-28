"""Update entity: reads the installed version over GATT and flashes pvvx firmware."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.util import dt as dt_util

from . import calib as calibmod
from . import config as cfgmod
from . import services as servicesmod
from .config import VERIFIED_VERSIONS
from .const import (
    BATTERY_MAX_AGE,
    CATALOG_POLL_INTERVAL,
    CATALOG_RETRY,
    CONF_BETA,
    CONF_CARRY_CALIB,
    CONF_HW_ID,
    CONF_MIN_BATTERY_V,
    CONF_PIN_BONDED,
    CONF_POLL_INTERVAL,
    CONF_UNVERIFIED,
    CONF_VERIFY_PENDING,
    CONF_VERSION,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    FIRST_READ_STAGGER,
    HA_STOP_WAIT,
    MIN_BATTERY_V,
    POLL_CHOICES,
    POST_FLASH_ATTEMPTS,
    POST_FLASH_DELAY,
    POST_FLASH_QUIET,
    POST_FLASH_RETRY,
    QUEUE_TIMEOUT,
    STOP_FLASH_WAIT,
    VERIFY_PENDING_MAX_AGE,
    WEAK_RSSI,
)
from .device import SilentLinkError, async_connected, describe_link, expected_path
from .errors import flash_error, flash_reason, ha_error, ota_error, validation_error
from .firmware import (
    HISTORY_PAGE,
    Catalog,
    Pin,
    Target,
    build_date,
    check_local_image,
    choose_target,
    installable_versions,
    is_checked_build,
    notes_between,
    pin_for,
    plain,
)
from .flash_session import FlashSession
from .ota import (
    MAX_BLE_OTA,
    FirmwareError,
    FirmwareFetchError,
    OtaError,
    OtaUnverified,
    PairingRequiredError,
    flash,
    fmt_version,
    parse_cfg,
    parse_version,
    read_cfg_raw,
    version_of_filename,
)
from .registry import attach_to_device, find_bthome_device
from .shared import PvvxConfigEntry, get_shared

PARALLEL_UPDATES = 0  # not limited here: the firmware queue (shared lock) already runs one operation at a time, and
# it needs the concurrent calls to queue them ("Update all"); a semaphore would hide the queue position
_LOGGER = logging.getLogger(__name__)
SERVICE_FLASH_FILE = "flash_file"
SERVICE_FLASH_LATEST = "flash_latest"
SERVICE_SET_ENCRYPTION = "set_encryption"
SERVICE_SET_PIN = "set_pin"


# Home Assistant's own schema types come from probatio now while cv/vol still hand out voluptuous objects: typed loosely here
_SCHEMAS: dict[str, dict[Any, Any]] = {
    "flash_file": {
        vol.Required("path"): cv.string,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("skip_board_check", default=False): cv.boolean,
    },
    "flash_latest": {
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("version"): cv.string,
    },
    "set_encryption": {
        vol.Required("enable"): cv.boolean,
        vol.Optional("key"): cv.string,
        vol.Optional("keep_key", default=False): cv.boolean,
    },
    "set_pin": {
        vol.Required("pin"): vol.All(vol.Coerce(int), vol.Range(min=0, max=999999)),
        vol.Optional("confirm", default=False): cv.boolean,
    },
}


def async_register_services(hass: HomeAssistant) -> None:
    """Register entity services (called once from async_setup)."""
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_FLASH_FILE,
        entity_domain="update",
        schema=_SCHEMAS["flash_file"],
        func="async_flash_file",
        admin_only=True,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_FLASH_LATEST,
        entity_domain="update",
        schema=_SCHEMAS["flash_latest"],
        func="async_flash_latest",
        admin_only=True,
    )

    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_ENCRYPTION,
        entity_domain="update",
        schema=_SCHEMAS["set_encryption"],
        func="async_set_encryption",
        admin_only=True,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_PIN,
        entity_domain="update",
        schema=_SCHEMAS["set_pin"],
        func="async_set_pin",
        admin_only=True,
        supports_response=SupportsResponse.OPTIONAL,
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: PvvxConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the update entity."""
    async_add_entities([PvvxUpdateEntity(hass, entry)])


@dataclass
class _PriorUnconfirmed:
    """What an earlier, unconfirmed flash held before a new flash took it over: put back when that flash fails early."""

    unconfirmed: tuple[int | None, bool]
    marker: dict[str, Any] | None
    issue_open: bool


class PvvxUpdateEntity(UpdateEntity):
    """Firmware update of one sensor."""

    _attr_has_entity_name = True
    _attr_name = None
    # volatile or diagnostic: a new state row on every change would fill the database (the signal strength moves with every
    # advertisement, the queue position with every operation). in_progress/update_percentage are already excluded by the
    # update component itself.
    _unrecorded_attributes = frozenset({"expected_proxy", "expected_proxy_rssi", "queued_position", "last_error"})
    _attr_should_poll = False  # own timers: the catalog (HTTP) and the device read (Bluetooth, an option) run apart
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.RELEASE_NOTES
        | UpdateEntityFeature.SPECIFIC_VERSION
    )

    def __init__(self, hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
        self._entry = entry
        self._address: str = entry.data[CONF_ADDRESS]
        self._name = entry.title
        self._attr_unique_id = f"{self._address}_firmware"
        # on the BTHome device if there is one, else on our own; _registry_event re-links later
        self._linked_id = attach_to_device(
            self, hass, self._address, entry.entry_id, entry.title, fmt_version(entry.data.get(CONF_VERSION))
        )
        self._store_cfg = entry.runtime_data
        self._verifying = False  # the transfer is over, the version check has not ended: shown as in progress
        self._unconfirmed: tuple[int | None, bool] | None = (
            None  # (expected version or None, must match exactly) of an unconfirmed flash; also in the verify_pending marker
        )
        self._seen_read = -1  # the store's read counter at the last evaluation of an unconfirmed flash
        self._catalog: Catalog | None = None
        self._catalog_error: str | None = None
        self._queued_task: asyncio.Task[None] | None = None  # set while this entity waits in the firmware queue
        self._own_session: FlashSession | None = None  # the session of the flash this entity runs now
        self._flash_task: asyncio.Task[Any] | None = None  # the task that runs a flash, from the queue to its end
        self._work: set[asyncio.Task[Any]] = set()  # background work of this entity that Home Assistant's stop cancels
        self._cancel_device_poll: Callable[[], None] | None = None
        self._poll_seconds_set: int | None = -1  # the interval the timer runs with (-1: none scheduled yet)

    async def async_added_to_hass(self) -> None:
        """Re-link when the BTHome device appears or disappears."""
        await super().async_added_to_hass()
        self.async_on_remove(self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_event))
        self.async_on_remove(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._async_ha_stopping))
        self.async_on_remove(self._store_cfg.async_add_listener(self._cfg_changed))
        self.async_on_remove(self._entry.add_update_listener(self._entry_updated))
        self._store_cfg.flash_latest = self.async_flash_latest  # the "Reflash firmware" button reuses this path
        self._store_cfg.async_notify()  # the button may have been added before this entity: refresh its availability
        self.async_on_remove(lambda: setattr(self._store_cfg, "flash_latest", None))
        self._spawn(self._async_first_update(), "pvvx_ota first read")
        self.async_on_remove(
            async_track_time_interval(self.hass, self._catalog_poll_due, timedelta(seconds=CATALOG_POLL_INTERVAL))
        )
        self.async_on_remove(self._stop_device_poll)
        self._schedule_device_poll()
        self._resume_verify()

    async def _async_first_update(self) -> None:
        """The setup already read the sensor (no entity exists without that), so only the catalog is needed. If it cannot be
        fetched the entity shows *unknown* and the fetch is retried soon (HTTP only, no Bluetooth), not only at the 12 h poll."""
        shared = get_shared(self.hass)
        assert shared.source is not None
        missing = False
        try:
            self._catalog = await shared.source.async_catalog()
        except FirmwareError as err:
            _LOGGER.warning("%s", err)
            missing = True
        await shared.source.async_history()
        if missing or not shared.source.history:
            self._schedule_catalog_retry(0)  # catalog or release notes missing: try again soon (HTTP only)
        self._cfg_changed()
        self.async_write_ha_state()

    @callback
    def _schedule_catalog_retry(self, attempt: int) -> None:
        if attempt >= len(CATALOG_RETRY):
            return  # from here on the 12 h poll tries again
        cancel = async_call_later(self.hass, CATALOG_RETRY[attempt], lambda _now: self._catalog_retry_due(attempt))
        self.async_on_remove(cancel)

    @callback
    def _catalog_retry_due(self, attempt: int) -> None:
        self._spawn(self._async_catalog_retry(attempt), "pvvx_ota catalog retry")

    async def _async_catalog_retry(self, attempt: int) -> None:
        shared = get_shared(self.hass)
        assert shared.source is not None
        if self._catalog is not None and shared.source.history:
            return
        try:
            self._catalog = await shared.source.async_catalog()
        except FirmwareError as err:
            _LOGGER.debug("%s (retry %d)", err, attempt + 1)
            self._schedule_catalog_retry(attempt + 1)
            return
        await shared.source.async_history()
        self.async_write_ha_state()
        if not shared.source.history:
            self._schedule_catalog_retry(attempt + 1)

    async def _entry_updated(self, hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
        """The entry changed (beta switch, poll interval, a version stored by a read): re-evaluate what is offered, and
        reschedule the device read only if its interval option changed (an unrelated update must not restart the timer)."""
        if self._poll_seconds() != self._poll_seconds_set:
            self._schedule_device_poll()
        self.async_write_ha_state()

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str, background: bool = False) -> None:
        """Start work of this entity as a task of the entry; Home Assistant's stop cancels it (``_async_ha_stopping``)."""
        create = self._entry.async_create_background_task if background else self._entry.async_create_task
        task = create(self.hass, coro, name)
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    async def _async_ha_stopping(self, _event: Event) -> None:
        """Home Assistant is stopping (it does not unload entries): cancel what runs, promptly, so that the shutdown does not
        wait for it. Before the end marker a transfer is stopped like on unload (the sensor keeps its old firmware); after it
        nothing new is started and the persisted check marker resumes at the next start. Queued flashes are dropped."""
        self._stop_device_poll()
        self._store_cfg.async_stop()  # a waiting batch and the first read
        for task in list(self._work):
            task.cancel()
        waiting = [t for t in (self._queued_task,) if t is not None and t is not self._flash_task]
        for task in waiting:
            task.cancel()
        session = self._store_cfg.session
        if session is not None:
            session.detach()  # a waiting check stops: the marker resumes it
            if session.verify_task is not None:
                session.verify_task.cancel()
        flash_task = self._flash_task
        if flash_task is not None and not flash_task.done():
            if session is not None and session.transferring and not session.end_marker_sent:
                session.stop_requested = True  # the clean stop of an unload: the sensor keeps its old firmware
            flash_task.cancel()
            waiting.append(flash_task)
        waiting += [t for t in self._work if not t.done()]
        if waiting:
            await asyncio.wait(waiting, timeout=HA_STOP_WAIT)

    # -- timers ----------------------------------------------------------
    def _poll_seconds(self) -> int | None:
        """The configured interval of the Bluetooth version read in seconds, None for "never" (on demand, after a flash)."""
        choice = self._entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        return POLL_CHOICES[choice] if choice in POLL_CHOICES else POLL_CHOICES[DEFAULT_POLL_INTERVAL]

    @callback
    def _stop_device_poll(self) -> None:
        if self._cancel_device_poll is not None:
            self._cancel_device_poll()
            self._cancel_device_poll = None

    @callback
    def _schedule_device_poll(self) -> None:
        """(Re)start the timer of the device read from the option; applies without a restart."""
        self._stop_device_poll()
        seconds = self._poll_seconds()
        self._poll_seconds_set = seconds
        if seconds is not None:
            self._cancel_device_poll = async_track_time_interval(
                self.hass, self._device_poll_due, timedelta(seconds=seconds)
            )

    @callback
    def _device_poll_due(self, _now: Any) -> None:
        self._spawn(self._async_poll_device_and_write(), "pvvx_ota device poll", background=True)

    async def _async_poll_device_and_write(self) -> None:
        await self._async_poll_device()
        self.async_write_ha_state()

    @callback
    def _catalog_poll_due(self, _now: Any) -> None:
        self._spawn(self._async_refresh_catalog_and_write(), "pvvx_ota catalog refresh")

    async def _async_refresh_catalog_and_write(self) -> None:
        await self._async_refresh_catalog()
        self.async_write_ha_state()

    @property
    def _version(self) -> int | None:
        """The installed version byte: the entry data the store writes with every read (no second copy here)."""
        version: int | None = self._entry.data.get(CONF_VERSION)
        return version

    @property
    def _hw_id(self) -> int | None:
        hw_id: int | None = self._entry.data.get(CONF_HW_ID)
        return hw_id

    @callback
    def _cfg_changed(self) -> None:
        """A read through the config store (the poll, the refresh button, a write) may carry a new version. The store has
        written it to the entry (which also writes this entity's state); here the failed-flash issues and an unconfirmed
        flash are judged on every fresh read."""
        if self._store_cfg.raw is None:
            return
        ver, _hw = parse_cfg(self._store_cfg.raw)
        if ver is None:
            return
        if self._seen_read != self._store_cfg.read_seq:  # a fresh read, not a notification about an old block
            self._seen_read = self._store_cfg.read_seq
            self._clear_flash_issues(ver)
            self._check_unconfirmed(ver)

    @callback
    def _registry_event(self, event: Any) -> None:
        if event.data["action"] == "update" and "connections" not in event.data.get("changes", {}):
            return
        device = find_bthome_device(self.hass, self._address, self._entry.entry_id)
        if (device.id if device else None) != self._linked_id:
            _LOGGER.debug("Device registry changed for %s, reloading to re-link", self._address)
            self._store_cfg.async_reload_when_idle(self._link_changed)

    def _link_changed(self) -> bool:
        device = find_bthome_device(self.hass, self._address, self._entry.entry_id)
        return (device.id if device else None) != self._linked_id

    # -- state ---------------------------------------------------------
    @property
    def in_progress(self) -> bool:
        """True during the transfer, while queued and until the post-flash version check ends (no percentage). A separate
        flag, because the update service resets ``_attr_in_progress`` when an install call returns."""
        return self._attr_in_progress or self._verifying

    @callback
    def _set_verifying(self, value: bool) -> None:
        if self._verifying != value:
            self._verifying = value
            if self.hass is not None and self.entity_id:
                self.async_write_ha_state()

    @property
    def installed_version(self) -> str | None:
        return fmt_version(self._version)

    @property
    def beta_wanted(self) -> bool:
        return bool(self._entry.options.get(CONF_BETA, False))

    @property
    def unverified_wanted(self) -> bool:
        return bool(self._entry.options.get(CONF_UNVERIFIED, False))

    def _target(self) -> Target | None:
        if self._catalog is None:
            return None
        return choose_target(self._catalog, self._hw_id, self.beta_wanted, self.unverified_wanted)

    @property
    def latest_version(self) -> str | None:
        target = self._target()
        if target is None:
            return None  # unknown (no catalog yet): neither "up to date" nor an update
        # firmware.json stores the version byte in decimal (89 == 0x59 == V5.9)
        return fmt_version(target.version)

    @property
    def release_url(self) -> str:
        return HISTORY_PAGE  # pvvx's "Firmware version history" table

    @property
    def _history(self) -> dict[int, str]:
        """pvvx's README version history from the one shared cache (empty until a fetch succeeded)."""
        source = get_shared(self.hass).source
        return {} if source is None else source.history

    def _is_current(self, target: Target) -> bool:
        return self._version is not None and self._version >= target.version

    def _unverified_note(self, target: Target) -> str | None:
        """A line for an offered version whose settings layout this integration has not compared (not for the installed one)."""
        if target.version in VERIFIED_VERSIONS or self._is_current(target):
            return None
        return (
            f"V{fmt_version(target.version)} is newer than this integration knows: after the flash, encryption and "
            "settings are not restored or checked and the settings entities are unavailable."
        )

    def _boundary_note(self, target: Target) -> str | None:
        """A paragraph for an offered version on the other side of the 5.7/5.8 EEPROM rewrite (not for an up to date sensor)."""
        if self._is_current(target) or not cfgmod.crosses_eep_boundary(self._version, target.version):
            return None
        calibration = "" if (self._version or 0) < calibmod.MIN_VERSION else "the temperature/humidity calibration, "
        comfort = "" if servicesmod.has_screen(self._entry) is False else ", the comfort parameters"
        note = (
            "**This update crosses firmware 5.8, which erases what the sensor stored.** After the flash the integration "
            f"writes back the BTHome encryption key, {calibration}the clock tick step{comfort} and the "
            "configuration settings, and sets the clock. The trigger and reed-switch settings and the device name "
            "return to their defaults."
        )
        if self._entry.data.get(CONF_PIN_BONDED):
            note += " The PIN is erased; set it again with `pvvx_ota.set_pin`."
        return note

    def _offsets_note(self, target: Target) -> str | None:
        """A line for an offered version from 4.7 on when the installed 4.2-4.6 firmware holds temperature/humidity offsets: they
        are not carried over (the new firmware keeps its calibration elsewhere)."""
        if self._is_current(target) or target.version < cfgmod.BLOCK_OFFSETS_BELOW:
            return None
        offsets = cfgmod.block_offsets(self._store_cfg.raw)
        if offsets is None:
            return None
        advice = (
            "set them again after the flash"
            if target.version >= calibmod.MIN_VERSION
            else "firmware 4.8 or newer can set them again"
        )
        return f"Calibration offsets (temperature {offsets[0]:+.1f} °C, humidity {offsets[1]:+.1f} %) are not carried over; {advice}."

    @property
    def release_summary(self) -> str | None:
        summary = self._release_summary()
        target = self._target()
        note = None if target is None else self._unverified_note(target)
        if target is not None and (offsets := self._offsets_note(target)) is not None:
            note = (
                offsets if note is None else f"{offsets} {note}"
            )  # data loss first: HA cuts the summary at 255 characters
        if note is None:
            return summary
        return note if summary is None else f"{note} {summary}"

    def _no_build_note(self) -> str | None:
        """Why nothing is offered although pvvx's list is known: there is no checked build for the sensor's board."""
        if self._catalog is None:
            return None
        try:
            board = self._catalog.board_for(self._hw_id)
        except FirmwareError:
            return None
        return (
            f"No checked build for {board}, so no update is offered. The option Offer unverified firmware gives "
            "pvvx's current build."
        )

    def _release_summary(self) -> str | None:
        target = self._target()
        if target is None:
            return self._no_build_note()
        if target.is_beta:
            return f"Beta firmware V{fmt_version(target.version)} (pre-release, not for everyday use)"
        held = None
        if target.held_back is not None and not self._is_current(target):
            held = (
                f"V{fmt_version(target.held_back)} is out but not verified yet; offering V{fmt_version(target.version)}. "
                "Turn on the option Offer unverified firmware to get it."
            )
        if target.note:
            note = f"Beta firmware: {target.note}; staying on stable"
            return note if held is None else f"{note}. {held}"
        if held is not None:
            return held
        # up to date: what the installed version brought; otherwise what the offered one brings
        row = self._history.get(
            self._version if self._is_current(target) and self._version is not None else target.version
        )
        return plain(row) if row else None

    def _build_note(self, target: Target) -> str | None:
        """Which build Install (or, on an up to date sensor, Reflash firmware) would flash."""
        current = self._is_current(target)
        if target.is_beta or (current and self._version != target.version):
            return None
        if not target.pinned and not self.unverified_wanted:
            return None  # no image for this hardware: nothing would be flashed
        action = "Reflash firmware" if current else "Install"
        version = fmt_version(target.version)
        pin = None
        if self._catalog is not None:
            try:
                pin = pin_for(target.version, self._catalog.board_for(self._hw_id))
            except FirmwareError:
                pass
        if target.pinned:
            assert pin is not None  # a pinned target is only chosen with an image for the board
            return (
                f"{action} flashes V{version}, build of {build_date(pin)}, the one checked with this integration. "
                "With the option Offer unverified firmware on, you get pvvx's current build."
            )
        note = f"{action} flashes pvvx's current build of V{version}."
        if pin is None:
            return note
        return f"{note} It may differ from the build of {build_date(pin)} checked with this integration."

    async def async_release_notes(self) -> str | None:
        """What changed between the installed and the offered version (pvvx's README history), newest first. An up to date
        sensor gets the notes of the version it runs."""
        target = self._target()
        if target is None:
            return None
        build = self._build_note(target)
        if self._is_current(target):
            row = None if self._version is None else self._history.get(self._version)
            if not row:
                return build
            current = f"**V{fmt_version(self._version)}** (installed, current): {row}\n\nSource: {HISTORY_PAGE}"
            return current if build is None else f"{build}\n\n{current}"
        notes = notes_between(self._history, self._version, target.version)
        if notes is None:
            notes = (
                "No release notes were found in pvvx's README for these versions. "
                f"See {HISTORY_PAGE} and https://github.com/pvvx/ATC_MiThermometer/commits/master"
            )
        else:
            notes += f"\n\nSource: {HISTORY_PAGE}"
        if build is not None:
            notes = f"{build}\n\n{notes}"
        if (boundary := self._boundary_note(target)) is not None:
            notes = f"{boundary}\n\n{notes}"
        if (offsets := self._offsets_note(target)) is not None:
            notes = f"**{offsets}**\n\n{notes}"
        warning = self._unverified_note(target)
        return notes if warning is None else f"**{warning}**\n\n{notes}"

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        latest, installed = parse_version(latest_version), parse_version(installed_version)
        return latest is not None and installed is not None and latest > installed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {"hardware_id": self._hw_id}
        if self._catalog is not None:
            attrs["beta_version"] = fmt_version(self._catalog.beta)
            attrs["beta_firmware_option"] = self.beta_wanted
            attrs["unverified_firmware_option"] = self.unverified_wanted
            target = self._target()
            if target is not None and target.note:
                attrs["beta_status"] = target.note
            try:
                attrs["board"] = self._catalog.board_for(self._hw_id)
            except FirmwareError:
                attrs["board"] = None
        if (note := self._battery_unknown_note()) is not None:
            attrs["battery_check"] = note
        if self._catalog_error:
            attrs["last_error"] = self._catalog_error
        path = expected_path(self.hass, self._address)
        if path is not None:
            attrs["expected_proxy"], attrs["expected_proxy_rssi"] = (
                path  # the likely path of the next connection or flash
            )
        waiting = get_shared(self.hass).waiting
        if self in waiting:
            attrs["queued_position"] = waiting.index(self) + 1
        return attrs

    # -- polling -------------------------------------------------------
    async def async_update(self) -> None:
        """On demand (homeassistant.update_entity): refresh the firmware list and read the installed version. The two also run on
        their own schedules (the list every 12 h over HTTP, the read per the poll-interval option)."""
        await self._async_refresh_catalog()
        await self._async_poll_device()

    async def _async_refresh_catalog(self) -> None:
        """The firmware list and release notes (HTTP only). Update offers depend on this, never on the Bluetooth poll interval."""
        shared = get_shared(self.hass)
        assert shared.source is not None
        try:
            self._catalog = await shared.source.async_catalog()
        except FirmwareError as err:
            _LOGGER.warning("%s", err)
        await shared.source.async_history()

    async def _async_poll_device(self) -> None:
        """Read the installed version over Bluetooth, best effort."""
        if self._store_cfg.quiet_left() > 0:
            # HA's own refresh right after the flash service would connect to a rebooting sensor (and a proxy that still
            # holds the old link refuses it); the scheduled post-flash check reads it later
            _LOGGER.debug("%s: version read skipped, the sensor is rebooting after a flash", self._name)
            return
        try:
            await self._async_read_device()
            self._catalog_error = None
        except HomeAssistantError as err:
            # not connectable now: keep the last known version, retry next poll
            self._catalog_error = str(err)
            self._store_cfg.mark_unreachable(err)  # one INFO line until it works again
            _LOGGER.debug("%s: version read skipped: %s", self._name, err)

    async def _async_read_device(self) -> None:
        shared = get_shared(self.hass)
        try:
            async with shared.lock:
                if (
                    self.hass.is_stopping
                ):  # waited for the lock while Home Assistant began to stop: no new Bluetooth work
                    raise ha_error("ha_stopping", name=self._name)
                async with async_connected(self.hass, self._address, self._name) as client:
                    raw = await read_cfg_raw(client)
                    await self._store_cfg.auto_clock(client, raw)  # in this connection anyway; never fatal
        except PairingRequiredError as err:
            self._store_cfg.pairing_lost(err)
            raise ota_error(self._name, err) from err
        except OtaError as err:
            raise ota_error(self._name, err) from err
        if parse_cfg(raw)[0] is None:
            raise ha_error("unrecognised_reply", name=self._name)
        self._store_cfg.set_raw(raw)  # records the version and hardware id in the entry and judges an unconfirmed flash

    def _clear_flash_issues(self, ver: int) -> None:
        """The failed/unconfirmed-flash issues go once a read shows a new version that is the latest one."""
        if self._unconfirmed is not None and self._unconfirmed[1]:
            return  # an unconfirmed flash to an older version: only reading exactly that version settles it
        target = self._target()
        if target is not None and ver >= target.version:
            self._store_cfg.flash_succeeded()

    @staticmethod
    def _version_differs(ver: int, expected: int | None, exact: bool) -> bool:
        """The read version is not what the flash should have left: not the expected one (a flash to an older release than the
        installed one), or below it (a newer sensor firmware than the expected one still counts as done)."""
        return expected is not None and ((ver != expected) if exact else (ver < expected))

    def _wrong_version(self, ver: int, expected: int) -> None:
        """A check or a later read found another version than the flash should have left: the image was not applied."""
        text = f"after the flash the sensor reports V{fmt_version(ver)} instead of V{fmt_version(expected)}"
        _LOGGER.warning("%s: %s; the new firmware was probably not applied", self._name, text)
        if self._store_cfg.entry_alive:
            self._store_cfg.flash_failed(
                text, "wrong_version", found=fmt_version(ver) or "?", expected=fmt_version(expected) or "?"
            )
        self._store_cfg.forget_pending_key()
        self._store_cfg.settle_failed_flash()  # the image was not applied: the snapshot of that flash has nothing to compare

    def _check_unconfirmed(self, ver: int) -> None:
        """A successful read while a flash is unconfirmed settles it, once: at or above the expected version (changed or not, a
        reflash of the installed version never changes it; a flash to an older version counts only when the read version equals
        it) the issue clears and the after-flash work runs; another version raises flash_failed instead."""
        if self._unconfirmed is None:
            return
        expected, exact = self._unconfirmed
        self._unconfirmed = None
        # the session holds the carry until the after-flash work has ended; "settling" keeps a new flash out meanwhile
        session = self._drop_unconfirmed() or self._store_cfg.open_session()
        session.state = "settling"
        if self._version_differs(ver, expected, exact):
            assert expected is not None
            self._wrong_version(ver, expected)
            self._store_cfg.end_session(session)
            self._store_cfg.clear_carry()  # nothing crossed the boundary: coefficients kept for it are not needed
            return
        self._store_cfg.flash_succeeded()
        self._spawn(self._async_after_settled(session), "pvvx_ota after-flash work")

    async def _async_after_settled(self, session: FlashSession | None) -> None:
        try:
            await self._async_after_flash_guarded()  # uses the key the session still carries, if any
        except asyncio.CancelledError:
            if session is not None and self.hass.is_stopping:
                # Home Assistant stops: the settling read already dropped the marker, so put it back and the next start's
                # first read settles it again and runs the work
                session.state = "unconfirmed"
                session.write_marker()
            raise
        except HomeAssistantError as err:
            _LOGGER.warning("%s: the work after the flash failed: %s", self._name, err)
        finally:
            self._store_cfg.end_session(session)

    async def _async_after_flash_guarded(self) -> None:
        """The after-flash work with a last resort: an unexpected error is logged and, when a key was carried (read before the
        work, which drops the carry itself), raises the encryption_key_replaced issue instead of losing the key silently.
        Errors of type HomeAssistantError pass through to the callers' own handling."""
        carried = self._store_cfg.carry_active
        try:
            await self._store_cfg.async_after_flash()
        except HomeAssistantError:
            raise
        except Exception:  # noqa: BLE001 - last resort
            _LOGGER.exception("%s: unexpected error in the work after the flash", self._name)
            self._store_cfg.after_flash_crashed(carried)

    def _capture_unconfirmed(self) -> _PriorUnconfirmed | None:
        """What a new flash takes over from an unconfirmed one (read before ``_drop_unconfirmed``)."""
        if self._unconfirmed is None:
            return None
        marker = self._entry.data.get(CONF_VERIFY_PENDING)
        return _PriorUnconfirmed(
            self._unconfirmed,
            dict(marker) if isinstance(marker, dict) else None,
            self._store_cfg.flash_unconfirmed_open(),
        )

    def _restore_unconfirmed(self, prior: _PriorUnconfirmed, session: FlashSession | None) -> None:
        """A flash that took over an unconfirmed one failed before the end marker: the earlier flash is unconfirmed again, with
        its marker and its issue, and the session keeps the key and coefficients it took over until a read settles it or a
        flash reaches the end marker."""
        self._unconfirmed = prior.unconfirmed
        self._seen_read = self._store_cfg.read_seq  # this flash's own read must not settle it
        if session is not None:
            session.state = "unconfirmed"
            marker = prior.marker or {}
            session.expected, session.exact = prior.unconfirmed
            session.unverified = bool(marker.get("unverified"))
        if prior.marker is not None:
            self._store_cfg.restore_verify_marker(prior.marker)
        if prior.issue_open:
            self._store_cfg.flash_unconfirmed()

    def _drop_unconfirmed(self) -> FlashSession | None:
        """Forget the unconfirmed state (memory, issue, marker). Returns the session that still held its carry, if any."""
        self._unconfirmed = None
        marker = self._entry.data.get(CONF_VERIFY_PENDING)
        if isinstance(marker, dict) and marker.get("state") == "unconfirmed":
            self._store_cfg.clear_verify_marker()
        self._store_cfg.flash_unconfirmed_cleared()
        session = self._store_cfg.session
        return session if session is not None and session.state == "unconfirmed" else None

    # -- install -------------------------------------------------------
    def _latest_plan(self, catalog: Catalog, ver: int | None, hw: int | None) -> Target:
        """What a request without a version flashes: the offered release; when the sensor runs something newer, the
        installed release again (if the catalog still has it) - never an older one by itself."""
        offered = choose_target(catalog, hw, self.beta_wanted, self.unverified_wanted)
        if offered is None:
            raise validation_error("no_verified_firmware", name=self._name)
        if ver is None or ver <= offered.version:
            return offered
        if ver == catalog.version and ver not in VERIFIED_VERSIONS:
            return Target(ver)
        raise validation_error(
            "installed_newer_than_offered",
            name=self._name,
            installed=fmt_version(ver),
            offered=fmt_version(offered.version),
        )

    def _check_latest(self, version: str | None) -> None:
        """Refuse a request without a version that would flash an older release, before the queue and any connection."""
        if version is None and self._version is not None and self._catalog is not None:
            self._latest_plan(self._catalog, self._version, self._hw_id)  # the list the entity already holds

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Install the latest release image for this device's board, or the release named in ``version`` (also older ones)."""
        self._check_latest(version)
        await self._async_flash(None, None, wanted=await self._async_wanted(version))

    async def async_flash_latest(self, force: bool = False, version: str | None = None) -> None:
        """Entity service: flash the latest release (even if up to date); ``version`` names another release instead."""
        self._check_latest(version)
        await self._async_flash(None, None, force=force, wanted=await self._async_wanted(version))

    def _record_build(
        self, record: dict[str, Any], fw: bytes, version: int | None, catalog: Catalog | None, hw_id: int | None
    ) -> None:
        """Note for the diagnostics and the log whether the image going over is the checked build for this board."""
        board = None
        if catalog is not None:
            try:
                board = catalog.board_for(hw_id)
            except FirmwareError:
                pass  # a forced local file for hardware pvvx's list has no image for
        sha = hashlib.sha256(fw).hexdigest()
        checked = is_checked_build(sha, version, board)
        record["image_sha256"], record["checked_build"] = sha, checked
        if checked is None:
            _LOGGER.info("%s: no checked build to compare this image with (SHA-256 %s)", self._name, sha)
        else:
            _LOGGER.info(
                "%s: the image is %s of V%s (SHA-256 %s)",
                self._name,
                "the checked build" if checked else "a different build than the checked one",
                fmt_version(version),
                sha,
            )

    def _pin(self, wanted: int, hw_id: int | None, catalog: Catalog) -> Pin:
        """The pinned image of a release for this sensor, or a validation error naming the releases that are allowed."""
        try:
            board = catalog.board_for(hw_id)
        except FirmwareError as err:
            raise validation_error("version_board_unknown", name=self._name, error=err) from err
        allowed = installable_versions(board, hw_id)
        pin = pin_for(wanted, board) if wanted in allowed else None
        if pin is None:
            raise validation_error(
                "version_not_available",
                version=fmt_version(wanted),
                name=self._name,
                board=board,
                allowed=", ".join(fmt_version(v) or "" for v in allowed) or "-",
            )
        return pin

    async def _async_wanted(self, version: str | None) -> int | None:
        """The release a specific-version request names, checked for this sensor (None: no version was named). A verified
        release is always the checked (pinned) build, also when it is the offered one."""
        if version is None:
            return None
        wanted = parse_version(version.strip().removeprefix("v").removeprefix("V"))
        if wanted is None:
            raise validation_error("version_format", version=version)
        shared = get_shared(self.hass)
        assert shared.source is not None
        try:
            catalog = await shared.source.async_catalog()
        except FirmwareError as err:
            raise validation_error("catalog_needed_for_version", error=err) from err
        if wanted == catalog.version and wanted not in VERIFIED_VERSIONS:
            return wanted  # an unverified catalog release asked for by name: its image comes from the catalog
        self._pin(wanted, self._hw_id, catalog)  # refuses before the queue and before any connection
        return wanted

    async def async_flash_file(self, path: str, force: bool = False, skip_board_check: bool = False) -> None:
        """Entity service: flash a local image (the file name must name the device's board, unless ``skip_board_check``)."""
        source = get_shared(self.hass).source
        assert source is not None
        if not skip_board_check:
            try:
                await source.async_catalog()  # live or the stored copy: the board is derived from it
            except FirmwareError as err:
                raise validation_error("catalog_needed_for_file", error=err) from err
        if not self.hass.config.is_allowed_path(path):
            raise validation_error("path_not_allowed", path=path)
        try:
            size = (await self.hass.async_add_executor_job(Path(path).stat)).st_size
            if size > MAX_BLE_OTA:  # before reading: a huge file must not be loaded into memory
                raise validation_error("file_too_big", path=path, size=size, limit=MAX_BLE_OTA)
            data = await self.hass.async_add_executor_job(Path(path).read_bytes)
        except OSError as err:
            raise validation_error("file_unreadable", path=path, error=err) from err
        await self._async_flash(data, Path(path).name, force=force, skip_board_check=skip_board_check)

    def _battery_voltage(self) -> float | None:
        """Battery voltage from the linked BTHome device's voltage sensor (no extra Bluetooth traffic), None if unknown."""
        return self._battery_lookup()[0]

    def _battery_lookup(self) -> tuple[float | None, str]:
        """The voltage and a note on why it is unknown (for the log); free of side effects, so a state write may call it.

        Only a state reported within ``BATTERY_MAX_AGE`` counts, the BTHome platform's sensor wins over others, and
        unavailable or unknown states are ignored."""
        note = "no BTHome voltage sensor"
        device_id = self.registry_entry.device_id if self.registry_entry else None
        if device_id is None:
            return None, note
        now = dt_util.utcnow()
        fresh: list[tuple[bool, float]] = []  # (is the BTHome platform, volts)
        stale_age: timedelta | None = None
        percent = False
        for ent in er.async_entries_for_device(er.async_get(self.hass), device_id):
            state = self.hass.states.get(ent.entity_id)
            if state is None or ent.platform == DOMAIN:
                continue
            device_class = ent.device_class or ent.original_device_class or state.attributes.get("device_class")
            if device_class == "battery" and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                percent = True
            if device_class != "voltage":
                continue
            try:
                volts = float(state.state)
            except ValueError:
                continue  # unavailable, unknown
            age = now - state.last_reported
            if age > BATTERY_MAX_AGE:
                stale_age = age if stale_age is None else min(stale_age, age)
                continue
            if state.attributes.get("unit_of_measurement") == "mV":
                volts /= 1000
            fresh.append((ent.platform == "bthome", volts))
        if fresh:
            return ([v for is_bthome, v in fresh if is_bthome] or [v for _, v in fresh])[0], note
        if stale_age is not None:
            hours = BATTERY_MAX_AGE.total_seconds() / 3600
            note = f"last voltage report {stale_age.total_seconds() / 3600:.1f} h ago, older than {hours:.0f} h"
        elif percent:
            note = "only a battery percentage is available, not converted to volts"
        return None, note

    def _battery_unknown_note(self) -> str | None:
        """Why a flash would go ahead without a battery check (no fresh voltage known), None when a voltage is known."""
        if self._battery_voltage() is not None:
            return None
        return f"battery level unknown ({self._battery_lookup()[1]}): a flash starts without a battery check"

    def _check_battery(self, force: bool, record: dict[str, Any] | None = None) -> None:
        """Refuse to flash a nearly empty sensor (a flash that dies half way is not what you want)."""
        volts = self._battery_voltage()
        limit = float(self._entry.options.get(CONF_MIN_BATTERY_V, MIN_BATTERY_V))
        if volts is None:
            note = self._battery_lookup()[1]
            if record is not None:
                record["battery"] = f"unknown, not checked ({note})"
            _LOGGER.warning("%s: battery voltage unknown (%s); flashing anyway", self._name, note)
        elif volts < limit:
            if not force:
                raise validation_error("battery_low", name=self._name, volts=f"{volts:.2f}", limit=f"{limit:.2f}")
            _LOGGER.warning("%s: battery %.2f V is below %.2f V, flashing anyway (force)", self._name, volts, limit)
        else:
            _LOGGER.debug("%s: battery %.2f V", self._name, volts)

    @asynccontextmanager
    async def _firmware_slot(self, shared: Any) -> AsyncIterator[None]:
        """One firmware/config operation at a time, first come first served: a second one waits (shown as in_progress
        with a queued_position) instead of being refused, so "Update all" flashes the sensors one after another."""
        if shared.lock.locked():
            shared.waiting.append(self)
            self._queued_task = asyncio.current_task()
            self._attr_in_progress = True  # queued: in progress without a percentage
            self._attr_update_percentage = None
            for waiting in list(shared.waiting):
                waiting.async_write_ha_state()
            _LOGGER.debug("%s: waiting for the firmware lock, position %s", self._name, len(shared.waiting))
            acquired = False
            try:
                async with asyncio.timeout(QUEUE_TIMEOUT):
                    await shared.lock.acquire()
                acquired = True
            except TimeoutError as err:
                raise ha_error("queue_timeout", name=self._name, hours=f"{QUEUE_TIMEOUT / 3600:.0f}") from err
            finally:
                shared.waiting.remove(self)
                self._queued_task = None
                if not acquired:  # timeout or cancelled (HA stopping, entry unloaded): leave cleanly
                    self._attr_in_progress = False
                for waiting in [self, *shared.waiting]:
                    if waiting.hass is not None and waiting.entity_id:
                        waiting.async_write_ha_state()
        else:
            await shared.lock.acquire()
        if self.hass.is_stopping:  # a flash that waited while Home Assistant began to stop does not start
            shared.lock.release()
            raise ha_error("ha_stopping", name=self._name)
        try:
            yield
        finally:
            shared.lock.release()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a queued operation cleanly when the entry is unloaded or removed."""
        self._verifying = False  # no state write from the cancelled check after the entity is gone
        task = self._queued_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        session = self._store_cfg.session
        if session is None:
            return
        session.detach()  # a waiting check stops; the verify_pending marker resumes it at the next setup
        if session.verify_task is not None and session.verify_task is not asyncio.current_task():
            session.verify_task.cancel()
        flash_task = session.transfer_task
        if session.transferring and flash_task is not None and flash_task is not asyncio.current_task():
            if session.end_marker_sent:
                return  # the sensor may be applying the image: let the transfer end, the marker resumes the check
            session.stop_requested = True  # before the end marker the sensor still has its old firmware: stop now
            flash_task.cancel()
            await asyncio.wait({flash_task}, timeout=STOP_FLASH_WAIT)

    def _weak_signal_notice(self) -> str | None:
        """A warning (never a refusal) if the proxy the flash will go through hears the sensor weakly."""
        path = expected_path(self.hass, self._address)
        if path is None or path[1] >= WEAK_RSSI:
            return None
        return (
            f"weak signal: {path[1]} dBm via {path[0]}, a flash through this link may be slow or fail; "
            "the transfer is stopped early if it is too slow"
        )

    @staticmethod
    async def _fetched[T](call: Awaitable[T]) -> T:
        """The firmware list or an image that cannot be fetched or does not pass the checks: its own reason (``download``)."""
        try:
            return await call
        except FirmwareError as err:
            raise FirmwareFetchError(str(err)) from err

    def _refuse_while_checking(self) -> None:
        """A flash must not start while the check of the one before is pending or running: it needs the key, coefficients and
        snapshot that flash holds. (An unconfirmed outcome does not block: the new flash takes them over, see begin_flash.)"""
        session = self._store_cfg.session
        if session is not None and not session.transferring and session.state != "unconfirmed":
            raise validation_error("flash_unsettled", name=self._name)

    async def _wait_quiet(self) -> None:
        """The sensor is rebooting (after a flash, a reboot or a setting): wait out what is left of the quiet period."""
        if self._store_cfg.quiet_left() <= 0:
            return
        was = self._attr_in_progress  # a flash that already owns the lock stays in progress afterwards
        self._attr_in_progress = True  # shown like a queued flash
        self.async_write_ha_state()
        try:
            await self._store_cfg.wait_quiet()
        finally:
            self._attr_in_progress = was
            self.async_write_ha_state()

    async def _async_flash(
        self,
        local: bytes | None,
        filename: str | None,
        force: bool = False,
        skip_board_check: bool = False,
        wanted: int | None = None,
    ) -> None:
        self._flash_task = asyncio.current_task()
        self._own_session = None
        try:
            await self._async_flash_run(local, filename, force, skip_board_check, wanted)
        except asyncio.CancelledError:
            session = self._own_session  # this flash's own, not an earlier unconfirmed one that is still pending
            if self.hass.is_stopping and not (session is not None and session.end_marker_sent):
                # queued, waiting for the reboot, downloading or connecting when Home Assistant stops: nothing was sent
                asyncio.current_task().uncancel()  # type: ignore[union-attr]
                raise ha_error("ha_stopping", name=self._name) from None
            raise
        finally:
            self._flash_task = None
            if (
                self._attr_in_progress or self._attr_update_percentage is not None
            ):  # a refusal inside the slot, or Home Assistant stopping after the queue
                self._attr_in_progress = False
                self._attr_update_percentage = None
                if self.hass is not None and self.entity_id:
                    self.async_write_ha_state()

    async def _async_flash_run(
        self,
        local: bytes | None,
        filename: str | None,
        force: bool,
        skip_board_check: bool,
        wanted: int | None,
    ) -> None:
        shared = get_shared(self.hass)
        assert shared.source is not None
        self._refuse_while_checking()
        await self._wait_quiet()  # before the slot: the shared lock is not held while one sensor reboots
        async with self._firmware_slot(shared):
            # the flash owns the lock: in progress without a percentage until the transfer starts at 0 % (connect, downloads,
            # reading the old settings); _async_flash resets it on every exit
            self._attr_in_progress = True
            self._attr_update_percentage = None
            self.async_write_ha_state()
            self._refuse_while_checking()
            await self._wait_quiet()  # only what was added while this flash waited in the queue
            record: dict[str, Any] = {"started": dt_util.utcnow().isoformat(), "result": "failed before the transfer"}
            keep_carry = False  # the carried key stays for the post-flash check (the image went over, or may have)
            session: FlashSession | None = None
            check_follows = False  # a post-flash version check is scheduled: the entity stays in progress until it ends
            expected: int | None = None  # the version byte this flash should leave on the sensor (None: a local file)
            exact = False  # the flash goes to an older release than the installed one: only exactly that version counts
            prior: _PriorUnconfirmed | None = None  # the unconfirmed flash this one took over
            notice = self._weak_signal_notice()
            if notice:
                _LOGGER.warning("%s", notice)
            try:
                self._check_battery(force, record)
                # a forced local file may go without any catalog: then there is no board to check it against
                catalog: Catalog | None = None
                if not (local is not None and skip_board_check):
                    catalog = await self._fetched(shared.source.async_catalog())
                async with async_connected(self.hass, self._address, self._name) as client:
                    t_conn = asyncio.get_running_loop().time()  # for the "time since connect" timing logs
                    raw = await read_cfg_raw(client)
                    ver, hw = parse_cfg(raw)
                    if ver is None:
                        raise FirmwareError("device did not answer like pvvx custom firmware; not flashing")
                    inherit = self._unconfirmed is not None  # an earlier flash is still unconfirmed
                    if inherit:
                        # this read is not allowed to settle it (the new flash's own check decides); the snapshot and the
                        # key/coefficients it still holds go to the new flash. A flash that fails before the end marker
                        # puts the unconfirmed state back (finally below).
                        prior = self._capture_unconfirmed()
                        self._drop_unconfirmed()
                    self._store_cfg.set_raw(raw)
                    await self._store_cfg.auto_clock(client, raw)  # never fatal
                    # snapshot (a flash can reset settings), then the session
                    session = self._own_session = self._store_cfg.begin_flash(inherit=inherit)
                    plan: Target | None = None
                    if local is None and wanted is None:
                        assert catalog is not None
                        plan = self._latest_plan(catalog, ver, hw)
                        if plan.pinned and not plan.is_beta:
                            wanted, plan = plan.version, None  # the checked build, not the catalog's image
                    elif local is None and wanted is not None:
                        assert catalog is not None
                        if wanted == catalog.version and wanted not in VERIFIED_VERSIONS:
                            plan = Target(wanted)  # the catalog's release asked for by name
                    if local is None and wanted is not None and plan is None:
                        assert catalog is not None
                        pin = self._pin(wanted, hw, catalog)  # with the hardware id just read
                        target = Target(wanted)
                        _LOGGER.info(
                            "%s: installing release V%s from commit %s%s",
                            self._name,
                            fmt_version(wanted),
                            pin.commit[:7],
                            " (older than the installed one)" if wanted < ver else "",
                        )
                        fw = await self._fetched(
                            shared.source.async_download_pinned(pin)
                        )  # size, SHA-256 and header are checked there
                    elif local is None:
                        assert catalog is not None
                        assert plan is not None
                        target = plan
                        # the file name was matched to the board in choose_target; size/CRC and the header's board byte follow in download
                        fw = await self._fetched(
                            shared.source.async_download(
                                target.source or catalog.image_for(hw), catalog.board_for(hw), target.version
                            )
                        )
                    else:
                        assert filename is not None
                        if skip_board_check:
                            _LOGGER.warning(
                                "%s: flashing %s WITHOUT checking that it is the right board for this sensor (skip_board_check)",
                                self._name,
                                filename,
                            )
                            check_local_image(local, filename, None)
                        else:
                            assert catalog is not None
                            check_local_image(local, filename, catalog.board_for(hw))  # raises for unknown hardware ids
                        fw = local
                    # a flash across the 5.7/5.8 EEPROM rewrite erases the bindkey: read it now (memory only) if it is on
                    await self._store_cfg.prepare_carry(
                        client, raw, target.version if local is None else version_of_filename(filename or "")
                    )
                    self._attr_update_percentage = 0
                    self._attr_in_progress = True
                    shared.set_flashing(self.hass, self._address)  # no configuration writes while the image goes over
                    self.async_write_ha_state()
                    record["link"] = describe_link(self.hass, client, self._address)
                    record["beta"] = bool(local is None and target.is_beta)
                    expected = target.version if local is None else None
                    exact = expected is not None and expected < ver
                    flash_version = target.version if local is None else version_of_filename(filename or "")
                    if flash_version is not None and flash_version not in VERIFIED_VERSIONS:
                        _LOGGER.info(
                            "%s: V%s is not a firmware version this integration has verified; encryption and settings "
                            "will not be restored or checked after the flash",
                            self._name,
                            fmt_version(flash_version),
                        )
                    _LOGGER.info(
                        "%s: flashing %s via %s",
                        self._name,
                        f"V{fmt_version(target.version)}" if local is None else filename,
                        record["link"],
                    )
                    self._record_build(record, fw, flash_version, catalog or self._catalog, hw)
                    session.expected, session.exact = expected, exact
                    session.write_marker()  # a restart during or after the transfer resumes the check
                    stats = await flash(
                        client,
                        fw,
                        self._set_progress,
                        connected_at=t_conn,
                        context=f"connected via {record['link']}",
                        on_end_marker=session.mark_end_marker_sent,
                    )
                    record.update(
                        stats, result="ok", blocks_per_s=round(stats["blocks"] / max(stats["seconds"], 0.1), 1)
                    )
                    _LOGGER.info("%s: flash finished in %.0f s", self._name, stats["seconds"])
                    keep_carry = True
                    check_follows = True
            except OtaError as err:
                text = (
                    f"{err} ({notice})" if notice else str(err)
                )  # the weak-signal hint: log, record and the generic text
                unverified = isinstance(err, OtaUnverified)
                reason = flash_reason(err)  # a translated reason is shown whole, with or without the hint
                record["result"] = f"unverified: {text}" if unverified else f"failed: {text}"
                if self._store_cfg.entry_alive:  # a removed entry gets no issue
                    self._store_cfg.flash_failed(
                        text, reason
                    )  # stays until a later flash, or the version check below, shows the new version
                _LOGGER.warning("%s: flash %s: %s", self._name, "not confirmed" if unverified else "failed", text)
                if unverified and session is not None:
                    keep_carry = True
                    check_follows = True
                    # the image may have been applied: read the version back like after a normal flash
                    session.start_quiet(POST_FLASH_QUIET)
                    self._schedule_check(session, expected, unverified=True)
                raise flash_error(self._name, reason, text) from err
            except ServiceValidationError:
                raise  # a refused request (battery, version, board): nothing went wrong with the sensor
            except HomeAssistantError as err:
                # no connection (not connectable, timeout, connect failed): the same repair issue as a failed transfer
                record["result"] = f"failed before the transfer: {err}"
                if self._store_cfg.entry_alive:
                    self._store_cfg.flash_failed(str(err), "connect")
                _LOGGER.warning("%s: flash failed before the transfer: %s", self._name, err)
                raise
            except asyncio.CancelledError:
                if session is not None and session.stop_requested:
                    # the entry is being unloaded before the end marker: the sensor keeps its old firmware
                    asyncio.current_task().uncancel()  # type: ignore[union-attr]
                    stopping = self.hass.is_stopping
                    text = (
                        f"{'Home Assistant stopped' if stopping else 'the integration was unloaded'} before the end "
                        "marker; the sensor keeps its old firmware"
                    )
                    record["result"] = f"cancelled: {text}"
                    _LOGGER.warning("%s: flash cancelled: %s", self._name, text)
                    if stopping:
                        raise ha_error("ha_stopping", name=self._name) from None
                    raise flash_error(self._name, "unloaded", text) from None
                if session is not None and session.end_marker_sent:
                    # cancelled after the end marker (shutdown): the image may have been applied, the next setup checks
                    keep_carry = True
                    session.unverified = True
                    session.write_marker()
                raise
            finally:
                try:
                    if session is not None:
                        session.transferring = False
                    before_end_marker = session is None or not session.end_marker_sent
                    if not keep_carry and prior is not None and before_end_marker:
                        # the flash took an unconfirmed one over and failed early: that one is unconfirmed again, with the key and
                        # coefficients it held (a flash applied meanwhile is still only settled by a read)
                        self._restore_unconfirmed(prior, session)
                    elif session is not None and not keep_carry:
                        session.clear_marker()  # the old firmware is still on the sensor: nothing to check
                        self._store_cfg.end_session(session)
                        if before_end_marker and not session.inherited:
                            self._store_cfg.forget_pending_key()  # failed before the end marker: no key crosses anything
                    if session is not None and not keep_carry and before_end_marker:
                        self._store_cfg.rollback_snapshot(
                            session
                        )  # nothing changed on the sensor: no comparison is due
                    self._store_cfg.last_flash = record
                    self._attr_in_progress = False
                    self._attr_update_percentage = None
                    self._verifying = check_follows  # no gap between the transfer and the check
                    self.async_write_ha_state()
                finally:
                    shared.set_flashing(
                        self.hass, None
                    )  # always: it notifies listeners, and a stuck flag blocks every write
        self._store_cfg.flash_succeeded()
        assert session is not None
        session.start_quiet(POST_FLASH_QUIET)
        self._schedule_check(session, expected)  # the quiet period starts now

    async def async_set_encryption(
        self, enable: bool, key: str | None = None, keep_key: bool = False
    ) -> dict[str, Any]:
        """Entity service. The bindkey is returned in the response data only (never state, attributes or log)."""
        return await self._store_cfg.async_set_encryption(enable, key, keep_key)

    async def async_set_pin(self, pin: int, confirm: bool = False) -> dict[str, Any]:
        """Entity service. With a PIN set, HA's Bluetooth stack/proxies (and so this integration) cannot connect any more."""
        if confirm is not True:
            raise validation_error("pin_needs_confirmation")
        return await self._store_cfg.async_set_pin(pin)

    @callback
    def _set_progress(self, pct: int) -> None:
        self._attr_update_percentage = pct
        self.async_write_ha_state()

    # -- post-flash verification ---------------------------------------
    async def _async_verify_after_flash(self, session: FlashSession | None = None) -> None:
        """Read the new version (up to POST_FLASH_ATTEMPTS tries, POST_FLASH_RETRY s apart), then bring encryption back and flag differing settings.

        ``unverified``: the flash ended without a clear result (the link stalled after the end marker). Reading the expected
        version then clears the failure issue; if the version cannot be read at all a repair issue says the flash may not
        have been applied."""
        session = session or self._store_cfg.open_session()
        if self._store_cfg.session is not session:
            return  # a newer flash replaced this session: its marker, key and snapshot are not ours any more
        self._set_verifying(True)
        settled = False
        try:
            settled = await self._async_verify_loop(session)
        finally:
            current = self._store_cfg.session is session
            if current:
                if session.state != "unconfirmed":
                    session.clear_carry()  # the carried key (if any) never outlives the check
                    self._store_cfg.end_session(session)
                # unconfirmed: the session stays with its key and settings until a read settles it or a new flash takes them
                self._set_verifying(False)  # success, unconfirmed, failure, cancel: never stays in progress
        # only a finished check (success, wrong version) clears the marker; a cancel (unload, restart) leaves it for the next
        # setup, and an unconfirmed end keeps it in the state "unconfirmed" until a read settles it
        if settled and current:
            session.clear_marker()

    async def _async_verify_loop(self, session: FlashSession) -> bool:
        """True: the check is over (clear the marker). False: it ended unconfirmed (the marker stays, state "unconfirmed")."""
        expected, unverified, exact = session.expected, session.unverified, session.exact
        for attempt in range(POST_FLASH_ATTEMPTS):
            try:
                await self._async_read_device()
                if self._store_cfg.session is not session:
                    return True  # replaced while reading: leave everything to the newer flash
                self.async_write_ha_state()
                if (
                    expected is not None
                    and self._version is not None
                    and self._version_differs(self._version, expected, exact)
                ):
                    self._wrong_version(self._version, expected)
                    return True
                self._store_cfg.flash_unconfirmed_cleared()
                self._unconfirmed = None
                if unverified and expected is not None and self._version == expected:
                    self._store_cfg.flash_succeeded()
                await self._async_after_flash_guarded()  # encryption flag back on, differing settings flagged
                return True
            except HomeAssistantError as err:
                if isinstance(err.__cause__, PairingRequiredError) and not isinstance(err.__cause__, SilentLinkError):
                    # logged, reported and (if possible) re-paired by the read: retrying would not help. The outcome stays
                    # open: a later read settles it
                    self._keep_unconfirmed(session)
                    return False
                _LOGGER.debug(
                    "%s: post-flash version check %s/%s failed: %s", self._name, attempt + 1, POST_FLASH_ATTEMPTS, err
                )
                await asyncio.sleep(POST_FLASH_RETRY)
        _LOGGER.warning(
            "%s: could not confirm the new version after flashing; installed version left unchanged",
            self._name,
        )
        self._store_cfg.flash_unconfirmed()
        self._keep_unconfirmed(session)
        return False

    def _keep_unconfirmed(self, session: FlashSession) -> None:
        """The check ended without an answer: remember it in memory and in the marker (no secrets), so the next successful
        read, also after a restart, settles it and runs the after-flash work once."""
        self._unconfirmed = (session.expected, session.exact)
        self._seen_read = self._store_cfg.read_seq  # the block in memory is not a read made after the flash
        session.state = "unconfirmed"
        session.write_marker()

    @callback
    def _resume_verify(self) -> None:
        """At setup (restart, reload, update of the integration): a check that was outstanding when the entry went away runs
        now. It waits out what is left of the quiet period, at least FIRST_READ_STAGGER (Bluetooth and the proxies may still be
        starting). The carried key did not survive, so a flash across the EEPROM boundary ends in the encryption_key_replaced issue; the coefficients did (entry data) and are written back."""
        marker = self._entry.data.get(CONF_VERIFY_PENDING)
        if not isinstance(marker, dict):
            return
        if marker.get("state") == "unconfirmed":
            # no check runs: the first successful read settles it. No age limit here, a limit would leave the flash
            # unconfirmed with nobody to tell (the next flash or the settling read replaces the marker)
            self._unconfirmed = (marker.get("expected"), bool(marker.get("exact")))
            _LOGGER.info("%s: a flash is still unconfirmed, the next successful read settles it", self._name)
            return
        age = dt_util.utcnow().timestamp() - float(marker.get("at") or 0)
        if age > VERIFY_PENDING_MAX_AGE:
            _LOGGER.debug("%s: dropping a stale post-flash check marker (%.0f s old)", self._name, age)
            self._store_cfg.clear_verify_marker()
            self._store_cfg.end_session()
            comfort = (
                self._store_cfg._persisted_comfort()
            )  # read first: calibration_not_carried drops the persisted values
            if self._entry.data.get(CONF_CARRY_CALIB) is not None:
                self._store_cfg.calibration_not_carried()  # the window is over, the coefficients were never written
            if comfort is not None:
                self._store_cfg.comfort_not_carried(comfort)  # the window is over, the parameters were never written
            self._store_cfg.drop_persisted_calib()  # and the tick step with them
            return
        delay = max(POST_FLASH_DELAY - max(age, 0.0), FIRST_READ_STAGGER)
        session = self._store_cfg.open_session(marker.get("expected"), bool(marker.get("unverified")))
        snap_version = (self._store_cfg.snapshot or {}).get("version")
        session.exact = (
            bool(marker["exact"])
            if "exact" in marker
            else marker.get("expected") is not None and snap_version is not None and marker["expected"] < snap_version
        )
        self._verifying = True  # shown as in progress while the resumed check waits and runs
        session.start_quiet(delay)
        _LOGGER.info("%s: resuming the post-flash version check in %.0f s", self._name, delay)
        self._schedule_verify(session, delay)

    def _schedule_check(self, session: FlashSession, expected: int | None, unverified: bool = False) -> None:
        """The image went over (or may have): persist the marker and start the timer of the version check."""
        session.expected, session.unverified = expected, unverified
        session.write_marker()
        self._schedule_verify(session)

    def _schedule_verify(self, session: FlashSession | None = None, delay: float | None = None) -> None:
        session = session or self._store_cfg.open_session()
        session.schedule_verify(lambda: self._async_verify_after_flash(session=session), delay)
