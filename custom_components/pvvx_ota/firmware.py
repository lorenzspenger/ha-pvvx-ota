"""Firmware catalog (pvvx firmware.json) and downloads."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import aiohttp
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import firmware_versions as pinned
from .config import VERIFIED_VERSIONS
from .const import CATALOG_MIN_INTERVAL, CATALOG_RETRY, CATALOG_TTL, MAX_DOWNLOAD, RAW_URL
from .ota import FirmwareError, board_of_filename, check_image, version_of_filename

_PATH_RE = re.compile(r"bin/[A-Za-z0-9_-]+\.bin")
# betafw entries may be full URLs (as in pvvx's web flasher); only pvvx's own GitHub locations are accepted
_URL_RE = re.compile(r"https://(?:raw\.githubusercontent\.com|github\.com)/pvvx/[A-Za-z0-9_./%-]+\.bin")
_SKIP = {"?", "", "/"}
_HISTORY_ROW = re.compile(r"^\|\s*(\d{1,2})\.(\d{1,2})\s*\|\s*(.*?)\s*\|?\s*$")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_LOGGER = logging.getLogger(__name__)
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
STORAGE_KEY = "pvvx_ota.firmware_catalog"
STORAGE_VERSION = 1
HISTORY_URL = RAW_URL + "README.md"
HISTORY_PAGE = "https://github.com/pvvx/ATC_MiThermometer#firmware-version-history"


@dataclass(frozen=True)
class Catalog:
    """Parsed firmware.json: latest stable version byte and image path per hardware id."""

    version: int
    beta: int | None
    images: tuple[str, ...]
    beta_images: tuple[str, ...] = ()  # "betafw" in firmware.json; usually absent

    def image_for(self, hw_id: int | None) -> str:
        """Image path for a hardware id; refuses unknown ids and '?' entries."""
        if hw_id is None or not 0 <= hw_id < len(self.images):
            raise FirmwareError(f"unknown hardware id {hw_id}; cannot pick a safe image")
        path = self.images[hw_id]
        if not _PATH_RE.fullmatch(path):
            raise FirmwareError(f"no BLE image for hardware id {hw_id}, use the web flasher")
        return path

    def beta_source_for(self, hw_id: int | None) -> tuple[str | None, str | None]:
        """(image path or URL, None) for the beta of a hardware id, or (None, why not)."""
        if self.beta is None:
            return None, "no beta firmware is published"
        if hw_id is None or not 0 <= hw_id < len(self.beta_images):
            return None, "no beta firmware for this hardware"
        src = self.beta_images[hw_id]
        if src in _SKIP:
            return None, "no beta firmware for this hardware"
        if ".." in src or not (_PATH_RE.fullmatch(src) or _URL_RE.fullmatch(src)):
            return None, "the beta image location is not an allowed pvvx GitHub address"
        return src, None

    def board_for(self, hw_id: int | None) -> str:
        """Board name (e.g. 'MHO_C401N') expected for a hardware id."""
        board = board_of_filename(self.image_for(hw_id))
        if board is None:
            raise FirmwareError(f"cannot derive board for hardware id {hw_id}")
        return board


def parse_catalog(data: dict[str, Any]) -> Catalog:
    """Parse the decoded firmware.json."""
    try:
        return Catalog(
            version=int(data["version"]),
            beta=int(data["betaver"]) if "betaver" in data else None,
            images=tuple(str(x) for x in data["custom"]),
            beta_images=tuple(str(x) for x in data["betafw"]) if isinstance(data.get("betafw"), list) else (),
        )
    except (KeyError, TypeError, ValueError, OverflowError) as err:
        raise FirmwareError(f"unexpected firmware.json format: {err}") from err


@dataclass(frozen=True)
class Target:
    """What the update entity offers: version byte, whether it is a beta, image source (None = stable image
    of the catalog), and an explanation when a requested beta is not used."""

    version: int
    is_beta: bool = False
    source: str | None = None
    note: str | None = None
    pinned: bool = (
        False  # a verified release: its image is the checked build from the pinned table, not pvvx's current one
    )
    held_back: int | None = None  # the newer, unverified release the catalog lists but that is not offered


def _stable_target(catalog: Catalog, hw_id: int | None, unverified_ok: bool) -> Target | None:
    """With the unverified option on: the catalog's stable release as pvvx publishes it now. Without it: the checked
    (pinned) build of that release, or, when the release is not verified, of the newest verified one that has a pinned
    image for this sensor's board. None: there is no checked build to offer."""
    if unverified_ok:
        return Target(catalog.version)
    try:
        board: str | None = catalog.board_for(hw_id)
    except FirmwareError:
        board = None
    allowed = installable_versions(board, hw_id)
    if catalog.version in VERIFIED_VERSIONS:
        if board is None:
            return Target(catalog.version)  # no image for this hardware at all: the flash says so and sends nothing
        return Target(catalog.version, pinned=True) if catalog.version in allowed else None
    if not allowed:
        return None
    return Target(allowed[-1], pinned=True, held_back=catalog.version)


def choose_target(catalog: Catalog, hw_id: int | None, beta_wanted: bool, unverified_ok: bool = False) -> Target | None:
    """The checked build of the newest verified release unless ``unverified_ok`` (the catalog's stable release as pvvx
    publishes it now, verified or not), or the beta when the beta option is on AND a beta image exists for this hardware,
    passes the same board check as stable images and is newer than the stable release (never a downgrade by itself). None:
    nothing is offered (there is no checked build for this board)."""
    stable = _stable_target(catalog, hw_id, unverified_ok)
    if not beta_wanted:
        return stable
    if stable is None:
        if catalog.version not in VERIFIED_VERSIONS:
            return None
        beta = choose_target(catalog, hw_id, True, True)  # a beta does not depend on the stable release's checked build
        return beta if beta is not None and beta.is_beta else None
    src, why = catalog.beta_source_for(hw_id)
    if src is None:
        return replace(stable, note=why)
    try:
        board = catalog.board_for(hw_id)
    except FirmwareError:
        return replace(
            stable, note="the board of the beta image cannot be verified (no stable image for this hardware)"
        )
    if board_of_filename(src) != board:
        return replace(stable, note="the beta image does not match this sensor's board")
    assert catalog.beta is not None
    if catalog.beta <= catalog.version:
        return replace(stable, note="no beta newer than the stable release")
    return Target(catalog.beta, True, src)


@dataclass(frozen=True)
class Pin:
    """One pinned release image: where it is fetched from and what the bytes must be."""

    version: int
    board: str
    commit: str
    path: str
    sha256: str
    size: int

    @property
    def url(self) -> str:
        return f"https://raw.githubusercontent.com/{pinned.REPO}/{self.commit}/{self.path}"


def installable_versions(board: str | None, hw_id: int | None) -> list[int]:
    """Releases (version bytes, ascending) that may be installed on a sensor of this board and hardware id: the verified
    versions that have a pinned image for the board and whose firmware already knows the hardware id."""
    if board is None:
        return []
    first = 0 if hw_id is None else pinned.HW_FIRST_VERSION.get(hw_id, 0)
    return [v for v in sorted(VERIFIED_VERSIONS) if board in pinned.IMAGES.get(v, {}) and v >= first]


def pin_for(version: int, board: str) -> Pin | None:
    """The pinned image of a release for a board, None if there is none."""
    entry = pinned.IMAGES.get(version, {}).get(board)
    if entry is None:
        return None
    commit = entry[2] if len(entry) > 2 else pinned.RELEASE_COMMITS[version]
    name = f"{board}_v{version:02x}.bin"
    path = name if version <= pinned.FLAT_UNTIL else f"bin/{name}"
    return Pin(version, board, commit, path, entry[0], entry[1])


def build_date(pin: Pin) -> str:
    """When the pinned build was committed, e.g. "26 August 2026" (from the generated table, never from a download)."""
    year, month, day = (int(x) for x in pinned.COMMIT_DATES[pin.commit].split("-"))
    return f"{day} {_MONTHS[month - 1]} {year}"


def is_checked_build(sha256: str, version: int | None, board: str | None) -> bool | None:
    """Whether an image with this SHA-256 is the pinned build of the release for this board; None when there is none to
    compare with (no version, no board, or no pinned image of the release for the board)."""
    pin = None if version is None or board is None else pin_for(version, board)
    return None if pin is None else pin.sha256 == sha256


def verify_pinned(fw: bytes, pin: Pin) -> None:
    """Refuse bytes that are not the pinned image: size and SHA-256 first, then the Telink checks, then (from 4.7 on) the
    board byte in the header."""
    if len(fw) != pin.size or hashlib.sha256(fw).hexdigest() != pin.sha256:
        raise FirmwareError(
            f"the downloaded image for {pin.board} V{pin.version >> 4}.{pin.version & 15} does not match its pinned checksum; not flashing"
        )
    check_image(fw)
    check_header_board(fw, pin.board, pin.version)


def check_header_board(fw: bytes, board: str, version: int | None) -> None:
    """Refuse an image whose header (byte 0x14, the board's device byte, set from 4.7 on) is that of another board. Applies
    to every image that is flashed: pinned, the catalog's latest, beta and local files. Not checked (the flash goes on, the
    reason is logged): a version below 4.7 or unknown (the byte means something else or the name carries no version), or a
    board without an entry in the table (a board newer than this integration)."""
    expected = pinned.DEVICE_BYTE.get(board)
    if version is None or version < pinned.HEADER_BOARD_FROM:
        _LOGGER.debug("image header board byte not checked for %s: no version of 4.7 or newer", board)
    elif expected is None:
        _LOGGER.info("image header board byte not checked: board %s is not in the device byte table", board)
    elif fw[0x14] != expected:
        raise FirmwareError(f"the image header is not that of board {board}; not flashing")


def parse_history(markdown: str) -> dict[int, str]:
    """Rows of pvvx's README "Firmware version history" table: version byte (5.9 -> 0x59) -> text (markdown kept)."""
    rows: dict[int, str] = {}
    in_section = False
    for line in markdown.splitlines():
        if line.startswith("#"):
            in_section = "firmware version history" in line.lower()
            continue
        if not in_section:
            continue
        m = _HISTORY_ROW.match(line)
        if m and (int(m[1]) <= 15 and int(m[2]) <= 15) and m[3].strip(" -"):
            rows[(int(m[1]) << 4) | int(m[2])] = m[3]
    return rows


def plain(text: str, limit: int = 255) -> str:
    """Markdown links/emphasis removed and shortened (release_summary is limited to 255 characters)."""
    t = _LINK.sub(r"\1", text).replace("`", "").replace("*", "").strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


def notes_between(history: dict[int, str], installed: int | None, target: int) -> str | None:
    """Markdown release notes of every version newer than ``installed`` up to ``target``, newest first."""
    versions = sorted(
        (
            v
            for v in history
            if (installed is None and v == target) or (installed is not None and installed < v <= target)
        ),
        reverse=True,
    )
    if not versions:
        return None
    return "\n\n".join(f"**V{v >> 4}.{v & 15}**: {history[v]}" for v in versions)


def check_local_image(fw: bytes, filename: str, expected_board: str | None) -> None:
    """Validate a user-supplied image against the board the device reported: the file name, then the board byte in the
    header. ``expected_board`` None: both board checks are skipped on request (signature, size and header length are still
    checked)."""
    check_image(fw)
    if expected_board is None:
        return
    board = board_of_filename(filename)
    if board is None or board != expected_board:
        raise FirmwareError(
            f"file name {filename!r} does not match this device's board {expected_board!r} "
            f"(expected {expected_board}_v<NN>.bin)"
        )
    check_header_board(fw, expected_board, version_of_filename(filename))


class FirmwareSource:
    """Cached, rate-limited access to the pvvx firmware repository."""

    def __init__(self, session: aiohttp.ClientSession, store: Store[dict[str, Any]] | None = None) -> None:
        self._session = session
        self._store = store  # the last good catalog and release notes survive a restart (None: not persisted)
        self._loaded = store is None
        self._catalog: Catalog | None = None
        self._catalog_raw: dict[str, Any] | None = None
        self._from_store = False  # the catalog in use is the stored copy, no live fetch has worked since the start
        self._fetched_at: float | None = None  # wall clock of the fetch the catalog came from
        self._history_fetched_at: float | None = None
        self._told_stored = False
        self._fetched = 0.0
        self._attempted = float("-inf")  # never attempted: monotonic() can be small right after a boot
        self._failures = 0  # consecutive failed fetches (reset by a success)
        self._lock = asyncio.Lock()  # concurrent callers share one fetch instead of racing the attempt marker
        self._history: dict[int, str] = {}
        self._history_fetched = 0.0
        self._history_attempted = float("-inf")
        self._history_failures = 0
        self._history_lock = asyncio.Lock()

    async def _async_ensure_loaded(self) -> None:
        """Load the stored copy once: it becomes the catalog (marked stale, so a live fetch is still tried at once with the
        normal retry and backoff) and the release notes. A missing or unreadable store is no problem."""
        if self._loaded:
            return
        self._loaded = True
        assert self._store is not None
        try:
            data = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a corrupt store file must not stop the integration
            _LOGGER.debug("The stored firmware list could not be read", exc_info=True)
            return
        if not isinstance(data, Mapping):
            return
        try:
            self._catalog = parse_catalog(data["catalog"])
            self._catalog_raw = dict(data["catalog"])
            self._fetched_at = float(data["fetched"])
            self._fetched = float("-inf")  # stale: the first call fetches live
            self._from_store = True
        except KeyError, TypeError, ValueError, FirmwareError:
            self._catalog = self._catalog_raw = self._fetched_at = None
        try:
            rows = {int(k): str(v) for k, v in data.get("history", {}).items()}
            if rows:
                self._history, self._history_fetched_at = rows, float(data["history_fetched"])
                self._history_fetched = float("-inf")
        except AttributeError, KeyError, TypeError, ValueError:
            self._history = {}

    async def _async_save(self) -> None:
        """Remember what was fetched (best effort: a failing disk must not break an update check)."""
        if self._store is None:
            return
        data: dict[str, Any] = {"history": {str(k): v for k, v in self._history.items()}}
        if self._catalog_raw is not None and self._fetched_at is not None:
            data |= {"catalog": self._catalog_raw, "fetched": self._fetched_at}
        if self._history and self._history_fetched_at is not None:
            data["history_fetched"] = self._history_fetched_at
        try:
            await self._store.async_save(data)
        except Exception:  # noqa: BLE001 - the stored copy is a convenience
            _LOGGER.debug("The firmware list could not be stored", exc_info=True)

    def summary(self) -> dict[str, Any]:
        """What is known about the catalog right now (diagnostics); no network access."""
        c = self._catalog
        return {
            "loaded": c is not None,
            "source": None if c is None else "stored" if self._from_store else "live",
            "fetched_at": None
            if self._fetched_at is None
            else dt_util.utc_from_timestamp(self._fetched_at).isoformat(),
            "stable_version": None if c is None else f"{c.version >> 4}.{c.version & 15}",
            "beta_version": None if c is None or c.beta is None else f"{c.beta >> 4}.{c.beta & 15}",
            "images": 0 if c is None else sum(1 for i in c.images if i not in _SKIP),
            "beta_images": 0 if c is None else sum(1 for i in c.beta_images if i not in _SKIP),
            "age_s": None if self._fetched_at is None else round(time.time() - self._fetched_at),
        }

    @property
    def history(self) -> dict[int, str]:
        """The cached version history right now (empty until a fetch succeeded); no network access. Entities read this, so
        which sensors show release notes does not depend on who asked first."""
        return self._history

    async def async_history(self) -> dict[int, str]:
        """The firmware version history from pvvx's README, cached like the catalog; never raises (notes are optional).
        Concurrent callers share one fetch; with no history at all a failed fetch is retried after 1, 5 and then 15 minutes."""
        async with self._history_lock:
            await self._async_ensure_loaded()
            now = time.monotonic()
            stale = not self._history or now - self._history_fetched > CATALOG_TTL
            if not self._history:
                wait = (
                    CATALOG_RETRY[min(self._history_failures, len(CATALOG_RETRY)) - 1]
                    if self._history_failures
                    else 0.0
                )
            else:
                wait = CATALOG_MIN_INTERVAL
            if stale and now - self._history_attempted >= wait:
                self._history_attempted = now
                try:
                    async with self._session.get(HISTORY_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        resp.raise_for_status()
                        rows = parse_history(await resp.text())
                    if rows:
                        self._history, self._history_fetched = rows, now
                        self._history_fetched_at = time.time()
                        self._history_failures = 0
                        await self._async_save()
                    else:
                        self._history_failures += 1
                except Exception:  # noqa: BLE001 - release notes are a nicety: keep the last ones, never break an update check
                    self._history_failures += 1
            return self._history

    def _retry_wait(self) -> float:
        """Seconds to wait before fetching again: a known catalog is only refreshed at the min interval; with none, retry
        soon (short backoff after failures, none before the first attempt)."""
        if self._catalog is not None:
            return CATALOG_MIN_INTERVAL
        if not self._failures:
            return 0.0
        return CATALOG_RETRY[min(self._failures, len(CATALOG_RETRY)) - 1]

    async def async_catalog(self) -> Catalog:
        """Return the catalog, refetching at most every CATALOG_TTL. Concurrent callers wait for the one fetch in flight; with
        no catalog at all a failed fetch is retried after 1, 5 and then 15 minutes (the catalog is plain HTTP)."""
        async with self._lock:
            await self._async_ensure_loaded()
            now = time.monotonic()
            stale = self._catalog is None or now - self._fetched > CATALOG_TTL
            if stale and now - self._attempted >= self._retry_wait():
                self._attempted = now
                try:
                    async with self._session.get(
                        RAW_URL + "firmware.json", timeout=aiohttp.ClientTimeout(total=20)
                    ) as resp:
                        resp.raise_for_status()
                        # raw.githubusercontent serves text/plain
                        raw = await resp.json(content_type=None)
                        self._catalog = parse_catalog(raw)
                    self._catalog_raw = raw
                    self._from_store = False
                    self._fetched_at = time.time()
                    self._fetched = now
                    self._failures = 0
                    self._told_stored = False
                    await self._async_save()
                except (aiohttp.ClientError, TimeoutError, ValueError, FirmwareError) as err:
                    self._failures += 1
                    if self._catalog is None:
                        raise FirmwareError(f"cannot fetch firmware list: {err}") from err
                    if self._from_store and not self._told_stored:
                        self._told_stored = True
                        _LOGGER.info(
                            "The firmware list could not be fetched (%s): using the copy stored %s",
                            err,
                            self.summary()["fetched_at"],
                        )
            if self._catalog is None:
                raise FirmwareError("firmware list not available yet")
            return self._catalog

    async def async_download(self, path: str, board: str | None = None, version: int | None = None) -> bytes:
        """Download and validate one image; with ``board`` the board byte in its header must match (``version``: the
        release the image is, see ``check_header_board``)."""
        if ".." in path or not (_PATH_RE.fullmatch(path) or _URL_RE.fullmatch(path)):
            raise FirmwareError(f"refusing odd image path {path!r}")
        url = path if path.startswith("https://") else RAW_URL + path
        fw = await self._fetch(url)
        check_image(fw)
        if board is not None:
            check_header_board(fw, board, version)
        return fw

    async def async_download_pinned(self, pin: Pin) -> bytes:
        """Download a pinned release image and check it against its pin (size, SHA-256, header)."""
        fw = await self._fetch(pin.url)
        verify_pinned(fw, pin)
        return fw

    async def _fetch(self, url: str) -> bytes:
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                resp.raise_for_status()
                # StreamReader.read(n) returns only what is buffered, so read in a loop up to the limit
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.content.iter_chunked(8192):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise FirmwareError("image bigger than the BLE OTA limit")
                    chunks.append(chunk)
                return b"".join(chunks)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise FirmwareError(f"download failed: {err}") from err
