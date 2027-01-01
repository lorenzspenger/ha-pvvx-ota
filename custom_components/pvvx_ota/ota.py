"""Telink OTA protocol of pvvx ATC_MiThermometer custom firmware (no Home Assistant imports).

Ported from https://github.com/pvvx/ATC_MiThermometer/blob/master/utils/ble_ota.py
(which ports TelinkMiFlasher.html). The GATT client is any object with the bleak
``BleakClient`` methods used in :class:`GattClient`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import struct
from collections.abc import Callable, Iterator
from typing import Any, Protocol

from bleak.exc import BleakCharacteristicNotFoundError, BleakError

_LOGGER = logging.getLogger(__name__)

OTA_CHAR = "00010203-0405-0607-0809-0a0b0c0d2b12"
CFG_CHAR = "00001f1f-0000-1000-8000-00805f9b34fb"
MAX_BLE_OTA = 0x20000  # bigger images need the web flasher's extended OTA
BLOCK = 16
# Blocks between status reads. Matches pvvx's TelinkMiFlasher (reads the status after every 8th block);
# measured 2026-11-28: 8, 10 and 12 worked, 16 aborted with "status read timed out".
OTA_STATUS_EVERY = 8
# ESP-IDF Bluedroid returns GATT_CONGESTED (143) when L2CAP TX buffers fill on a shared proxy: drain and throttle
# rather than failing the flash or re-sending already-enqueued NO_RSP writes.
CONGESTED_DRAIN = 0.25
CONGESTED_MIN_WINDOW = 4
CONGESTED_WINDOW_STEP = 2
CONGESTED_PACE_STEP = 0.005
CONGESTED_PACE_MAX = 0.02
CONGESTED_STATUS_RETRIES = 3
SLOW_BLOCKS_PER_S = (
    15.0  # below this rate (normal: 60 and more) a flash is not worth the battery: stopped before the end marker
)
SLOW_PROBE_SECONDS = 3.0  # data seconds over which the rate is judged (at the next status window), once, then once more after a new request
OTA_ERRORS = [
    "Success",
    "Lost one or more packets",
    "CRC error in data",
    "Writing data to flash",
    "Lost last one or more packets",
    "Timeout",
    "Firmware CRC check",
]
WRITE_TIMEOUT = 10.0
CFG_TIMEOUT = 10.0
FLASH_TIMEOUT = 90 * 60.0
# Data blocks as write-without-response: with write-with-response every 16-byte block costs a full
# connection-event round trip (measured ~0.6 s/block through an ESPHome proxy). Loss is still caught by
# the status poll every OTA_STATUS_EVERY blocks.
DATA_RESPONSE = False
END_MARKER_GRACE = 8.0  # seconds to watch the device after the end marker

# Connection parameters asked of the proxy for the transfer: min/max interval 6 (x1.25 ms = 7.5 ms), latency 0,
# supervision timeout 600 (x10 ms = 6 s). The sensor asks for 20 ms / latency 49 about 1 s after connecting and the proxy's
# Bluedroid accepts that, so the request is made right before the start command and once more after it.
FAST_LINK = (6, 6, 0, 600)
FAST_LINK_TIMEOUT = 10.0
DISCONNECT_AFTER_FLASH_TIMEOUT = 8.0
DELAYED_REREQUEST_AFTER = 2.0  # s since connect: the sensor asks for 20 ms/latency 49 about 1 s after connecting
TIMING_LOG_SECONDS = 15.0  # log every status window for this long after the start
# How long a silent sensor with the link still up is given after the end marker before the flash counts as unverified: the supervision
# timeout we ask for (FAST_LINK[3] x 10 ms) plus a margin, since a link only counts as lost when that timeout runs out.
STALL_WINDOW = FAST_LINK[3] / 100 + 4.0


class OtaError(Exception):
    """Base class for OTA failures."""


class OtaTimeout(OtaError):
    """A GATT operation or the whole flash took too long."""


class OtaLinkLost(OtaError):
    """The Bluetooth link failed (BleakError/OSError) while sending: the sensor keeps its old firmware."""


class OtaUnverified(OtaError):
    """The end marker was sent, then the link stalled (no answer, link still up): the flash may or may not have been applied."""


class OtaDeviceError(OtaError):
    """The device reported an OTA error status."""


class OtaSlowLink(OtaError):
    """The link is too slow for a flash (stopped before the end marker: the sensor keeps its old firmware)."""


class NotPvvxError(OtaError):
    """The sensor is reachable but is not pvvx: no config characteristic, or it acknowledged the 0x55 write and never answered."""


class ProbeLinkError(NotPvvxError):
    """The probe got no (or only a partial) answer: timeout, dropped link or Bluetooth error. The sensor did not say it is
    not pvvx, so callers that tell the user "not pvvx" must treat this as a link problem instead. Still a NotPvvxError, so
    the PIN logic (a silent probe on a bonded link) is unchanged."""


class PairingRequiredError(OtaError):
    """The device asks for pairing, i.e. it has a PIN set (and, for a bonded sensor, the bond does not work)."""


PAIRING_HINT = (
    "this sensor has a PIN set (it asks for pairing before it answers). Pair it through an ESPHome proxy with the pairing "
    "package (docs/pin-sensors.md), or remove the PIN in TelinkMiFlasher"
)


def looks_like_pairing_error(err: BaseException) -> bool:
    """Heuristic on bleak/BlueZ/ESPHome error text for 'needs pairing/encryption'."""
    text = str(err).lower()
    return any(w in text for w in ("authentic", "encrypt", "pairing", "insufficient", "not permitted"))


class FirmwareError(OtaError):
    """The firmware image is unusable or does not fit the device."""


class FirmwareFetchError(FirmwareError):
    """The firmware list or an image could not be fetched, or did not pass the checks of the download."""


class GattClient(Protocol):
    """Subset of bleak's BleakClient used here."""

    async def start_notify(self, char: str, callback: Callable[..., Any], /) -> None: ...
    async def stop_notify(self, char: str, /) -> None: ...
    async def write_gatt_char(self, char: str, data: bytes, response: bool) -> None: ...
    async def read_gatt_char(self, char: str, /) -> bytearray: ...


def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def ota_packets(fw: bytes) -> Iterator[tuple[int, bytes]]:
    """Yield (index, packet): 16-byte blocks as [idx LE16][data][crc16 LE16], then the end marker."""
    fw += b"\xff" * (-len(fw) % BLOCK)
    n = len(fw) // BLOCK
    for i in range(n):
        p = struct.pack("<H", i) + fw[i * BLOCK : (i + 1) * BLOCK]
        yield i, p + struct.pack("<H", crc16_modbus(p))
    yield n, bytes.fromhex("02ff") + struct.pack("<HH", n - 1, ~(n - 1) & 0xFFFF)


def parse_cfg(r: bytes) -> tuple[int | None, int | None]:
    """Parse the reply to command 0x55 -> (firmware version byte, hardware id)."""
    if len(r) < 10 or r[0] != 0x55:
        return None, None
    ver = r[1]
    if len(r) < 12:
        return ver, None
    hver = r[11] & 0x87 if ver < 0x36 else r[11]
    if ver >= 0x48:
        return ver, hver
    hw = hver & 0x0F
    return ver, 16 + (r[10] & 0x7F) if hw == 0x0F else hw


def fmt_version(v: int | None) -> str | None:
    """Version byte 0x59 -> '5.9'."""
    return None if v is None else f"{v >> 4}.{v & 15}"


def parse_version(s: str) -> int | None:
    """'5.9' -> 0x59."""
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", s)
    if not m or int(m[1]) > 15 or int(m[2]) > 15:
        return None
    return (int(m[1]) << 4) | int(m[2])


def check_image(fw: bytes) -> None:
    """Reject anything that is not a Telink image of BLE-OTA size."""
    if len(fw) < 16 or fw[8:12] != b"KNLT":
        raise FirmwareError("not a Telink firmware image (missing KNLT signature)")
    if len(fw) > MAX_BLE_OTA:
        raise FirmwareError("image too big for BLE OTA, use the web flasher")
    declared = struct.unpack_from("<I", fw, 0x18)[0]  # Telink header: image size
    if declared != len(fw):
        raise FirmwareError(f"image is truncated or corrupt: header says {declared} bytes, got {len(fw)}")


def board_of_filename(name: str) -> str | None:
    """'bin/MHO_C401_v59.bin' -> 'MHO_C401'; None if it does not look like a release image."""
    m = re.fullmatch(r"(?:.*/)?([A-Za-z0-9_-]+?)_v[0-9a-fA-F]+\.bin", name)
    return m[1] if m else None


def version_of_filename(name: str) -> int | None:
    """'bin/MHO_C401_v59.bin' -> 0x59; None if the name does not carry a two digit version."""
    m = re.fullmatch(r"(?:.*/)?[A-Za-z0-9_-]+?_v([0-9a-fA-F]{2})\.bin", name)
    return int(m[1], 16) if m else None


async def read_cfg(client: GattClient, timeout: float = CFG_TIMEOUT) -> tuple[int | None, int | None]:
    """Query version and hardware id (see read_cfg_raw)."""
    return parse_cfg(await read_cfg_raw(client, timeout))


async def read_cfg_raw(client: GattClient, timeout: float = CFG_TIMEOUT) -> bytes:
    """Read the config block (reply to command 0x55).

    Without a PIN, pvvx firmware uses no security at all (No_Security, plain read/write permissions). With a PIN set it
    asks for pairing and gives the command and OTA characteristics ATT_PERMISSIONS_SECURE_CONN_RDWR. This function does
    not pair: "insufficient encryption/authentication" is raised as PairingRequiredError, and the caller (device.py)
    decides whether to encrypt with a stored bond or pair again through a proxy (pairing.py)."""
    return await _transact(client, b"\x55", timeout)


async def send_command(
    client: GattClient, request: bytes, expect: int, timeout: float = CFG_TIMEOUT, log: bool = True
) -> bytes:
    """One command on the config characteristic; returns the notification starting with ``expect``.

    ``log=False`` keeps the traffic out of the log (bindkey, PIN)."""
    return await _transact(client, request, timeout, expect, log)


async def write_cfg(client: GattClient, payload: bytes, timeout: float = CFG_TIMEOUT) -> bytes:
    """Write the config (command 0x55 + cfg bytes, no version byte); returns the block the device reports back."""
    return await _transact(client, b"\x55" + payload, timeout)


async def _stop_notify_quietly(client: GattClient) -> None:
    try:
        async with asyncio.timeout(2):
            await client.stop_notify(CFG_CHAR)
    except Exception:  # noqa: BLE001 - best effort
        pass


# what a command that is not the first (version/config) read is called in "no answer" errors
_COMMAND_NAMES = {0x23: "clock", 0x24: "tick step", 0x25: "calibration"}


def _is_missing_characteristic(err: Exception) -> bool:
    """The sensor answered the service discovery and has no config characteristic (a real "not pvvx"), as opposed to a link error."""
    return isinstance(err, (KeyError, BleakCharacteristicNotFoundError))


async def _transact(client: GattClient, request: bytes, timeout: float, expect: int = 0x55, log: bool = True) -> bytes:
    """Send ``request`` to the config characteristic and return the 0x55 notification the device answers with."""
    reply: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

    def on_notify(_char: object, data: bytearray) -> None:
        if data[:1] == bytes([expect]) and not reply.done():
            reply.set_result(bytes(data))

    acknowledged = False
    try:
        async with asyncio.timeout(timeout):
            await client.start_notify(CFG_CHAR, on_notify)
            await client.write_gatt_char(CFG_CHAR, request, response=True)
            acknowledged = True
            result = await reply
    except TimeoutError as err:
        # a pvvx device answers within milliseconds once connected
        _LOGGER.debug("No %#04x notification within %s s", expect, timeout)
        connected = getattr(client, "is_connected", True)
        await _stop_notify_quietly(client)
        if acknowledged and connected:
            # the sensor took the write over a live link and stayed silent: it has the characteristic but is not pvvx
            # (e.g. ATC1441 firmware), so retrying would never help
            raise NotPvvxError(f"no answer to the {_COMMAND_NAMES.get(expect, 'version')} request") from err
        raise ProbeLinkError(f"no answer to the {_COMMAND_NAMES.get(expect, 'version')} request") from err
    except Exception as err:
        _LOGGER.debug("Config transaction failed: %s: %s", type(err).__name__, err if log else "(details withheld)")
        await _stop_notify_quietly(client)  # leave no stale subscription behind
        if looks_like_pairing_error(err):
            raise PairingRequiredError(f"{PAIRING_HINT} [{type(err).__name__}: {err}]") from err
        if _is_missing_characteristic(err):
            raise NotPvvxError(f"no pvvx config characteristic: {err}") from err
        raise ProbeLinkError(
            f"link error while probing the config characteristic: {type(err).__name__}: {err}"
        ) from err
    if log:
        _LOGGER.debug("Config reply: %s", result.hex())
    await _stop_notify_quietly(client)
    return result


async def flash(
    client: GattClient,
    fw: bytes,
    progress: Callable[[int], None] | None = None,
    write_timeout: float = WRITE_TIMEOUT,
    total_timeout: float = FLASH_TIMEOUT,
    status_every: int = OTA_STATUS_EVERY,
    connected_at: float | None = None,
    context: str = "",
    on_end_marker: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Send an image. Returns after the end marker; the device then verifies and reboots.

    ``connected_at`` (event-loop time of the connect) and ``context`` (which proxy/RSSI) only feed the timing logs.
    ``on_end_marker`` is called right before the end marker is written: up to then a cancelled transfer leaves the old firmware."""
    check_image(fw)
    marker_sent = False

    def marker() -> None:
        nonlocal marker_sent
        marker_sent = True
        if on_end_marker is not None:
            on_end_marker()

    try:
        async with asyncio.timeout(total_timeout):
            return await _flash(client, fw, progress, write_timeout, status_every, connected_at, context, marker)
    except TimeoutError as err:
        if marker_sent:  # the end marker went out: the image may have been applied
            raise OtaUnverified(
                "the flash timed out after the end marker was sent; it may or may not have been applied"
            ) from err
        raise OtaTimeout("flash timed out") from err


def _is_congested(err: BaseException) -> bool:
    """Return whether ``err`` is Bluedroid's GATT_CONGESTED (0x8F = 143) buffer-full error."""
    return isinstance(err, BleakError) and ("error=143" in str(err) or "Congested" in str(err))


async def _write(client: GattClient, data: bytes, response: bool, timeout: float) -> bool:
    try:
        async with asyncio.timeout(timeout):
            await client.write_gatt_char(OTA_CHAR, data, response=response)
    except TimeoutError as err:
        raise OtaTimeout("GATT write timed out") from err
    except (BleakError, OSError) as err:
        if not response and _is_congested(err):
            _LOGGER.debug("OTA write hit GATT 143 (Congested); pausing to drain TX buffer")
            await asyncio.sleep(CONGESTED_DRAIN)
            return True
        raise OtaLinkLost(f"the link failed during the transfer: {type(err).__name__}: {err}") from err
    return False


async def _status(client: GattClient, wt: float, where: str) -> bool:
    """Read the OTA status; this is also a sync point: queued no-response writes are processed first."""
    congested = 0
    timed_out = False
    while True:
        try:
            async with asyncio.timeout(wt):
                st = await client.read_gatt_char(OTA_CHAR)
        except TimeoutError as err:
            if not timed_out and getattr(client, "is_connected", True):
                timed_out = True
                _LOGGER.debug("OTA status read timed out %s; retrying once", where)
                await asyncio.sleep(min(CONGESTED_DRAIN, wt))
                continue
            raise OtaTimeout("status read timed out") from err
        except (BleakError, OSError) as err:
            if _is_congested(err) and congested < CONGESTED_STATUS_RETRIES:
                congested += 1
                _LOGGER.debug("OTA status read hit GATT 143 (Congested) %s (attempt %s); draining", where, congested)
                await asyncio.sleep(CONGESTED_DRAIN * congested)
                continue
            raise OtaLinkLost(f"the link failed during the transfer: {type(err).__name__}: {err}") from err
        if st and st[0]:
            msg = OTA_ERRORS[st[0]] if st[0] < len(OTA_ERRORS) else str(st[0])
            raise OtaDeviceError(f"OTA error {where}: {msg}")
        return congested > 0 or timed_out


async def _release_link(client: GattClient) -> None:
    """Disconnect right after the end marker: the sensor reboots only once the link is gone, and a link left open
    keeps it from advertising (and a proxy slot busy) for minutes."""
    disconnect = getattr(client, "disconnect", None)
    if disconnect is None:
        return
    try:
        async with asyncio.timeout(DISCONNECT_AFTER_FLASH_TIMEOUT):
            await disconnect()
        _LOGGER.debug("Link released after the end marker")
    except Exception as err:  # noqa: BLE001 - e.g. already gone because the sensor rebooted
        _LOGGER.debug("Releasing the link after the end marker ended with %s: %s", type(err).__name__, err)


def link_dropped(client: GattClient, err: BaseException) -> bool:
    """Whether a failed read after the end marker means the link is gone (the sensor rebooted) and not that it stalled.

    Disconnect-type outcomes only: the client says it is not connected, or the error is a connection error (BleakError,
    ConnectionError, EOFError). A timeout with the link still up is not a reboot."""
    if getattr(client, "is_connected", True) is False:
        return True
    if isinstance(err, TimeoutError):
        return False
    return isinstance(err, (BleakError, ConnectionError, EOFError))


async def _after_marker(client: GattClient) -> None:
    """Watch what the device does after the end marker.

    Success: it checks the image CRC and reboots, so the link drops. The sensor is gone at once, but the link only counts as
    lost when the supervision timeout we asked for runs out (about 6 s later, longer through a proxy), so until then reads
    just time out with the client still connected: a timeout alone is no verdict. Only a disconnect ends the watch as success.
    Stall: still connected and still silent after STALL_WINDOW (supervision timeout plus a margin): OtaUnverified, nothing
    is claimed.
    Failure: it stays connected and reports a status code (e.g. "Firmware CRC check").
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    answered = 0  # status reads that said 0: the device is still there and has not rebooted
    while True:
        await asyncio.sleep(1 if END_MARKER_GRACE else 0)
        try:
            async with asyncio.timeout(3):
                st = await client.read_gatt_char(OTA_CHAR)
        except Exception as err:  # noqa: BLE001 - classified below
            if link_dropped(client, err):
                _LOGGER.debug("After the end marker the device went away (%s): it is rebooting", type(err).__name__)
                return
            if loop.time() - started >= STALL_WINDOW:
                raise OtaUnverified(
                    f"after the end marker the sensor stopped answering for {STALL_WINDOW:.0f} s with the link still up "
                    f"({type(err).__name__}); the flash may or may not have been applied"
                ) from err
            _LOGGER.debug(
                "No answer after the end marker (%s), the link is still up: waiting for it to drop", type(err).__name__
            )
            continue
        code = st[0] if st else 0
        _LOGGER.debug("Status %s s after the end marker: %s", answered, code)
        if code:
            msg = OTA_ERRORS[code] if code < len(OTA_ERRORS) else str(code)
            raise OtaDeviceError(f"device rejected the image after the end marker: {msg}")
        answered += 1
        if answered > END_MARKER_GRACE:
            break
    _LOGGER.warning(
        "Device is still connected %s s after the end marker with status 0: it did not reboot", END_MARKER_GRACE
    )
    raise OtaDeviceError("device did not reboot after the end marker; the new firmware was not activated")


async def request_fast_link(client: GattClient, when: str) -> bool:
    """Ask the proxy for a short connection interval (habluetooth -> bleak-esphome, feature flag
    CONNECTION_PARAMS_SETTING). Never fatal: every failure or missing method is logged and the flash goes on.
    Returns True if the call went through (older layers only log a warning and return, which looks the same here)."""
    method = getattr(client, "set_connection_params", None)
    if method is None:
        _LOGGER.debug(
            "Connection params (%s): this client has no set_connection_params; link stays as negotiated", when
        )
        return False
    try:
        async with asyncio.timeout(FAST_LINK_TIMEOUT):
            await method(*FAST_LINK)
    except Exception as err:  # noqa: BLE001 - old proxy firmware, no backend support, timeout...
        _LOGGER.debug("Connection params (%s): not set (%s: %s); continuing", when, type(err).__name__, err)
        return False
    _LOGGER.debug(
        "Connection params (%s): requested interval %s-%s (x1.25 ms), latency %s, timeout %s (x10 ms) via %s",
        when,
        FAST_LINK[0],
        FAST_LINK[1],
        FAST_LINK[2],
        FAST_LINK[3],
        type(client).__module__,
    )
    return True


async def _start_transfer(
    client: GattClient, wt: float, loop: asyncio.AbstractEventLoop, t_conn: float, connect_known: bool
) -> None:
    """Start commands plus the fast-connection requests around them."""

    def since_connect() -> str:
        return f"+{loop.time() - t_conn:.2f} s since connect"

    await request_fast_link(client, f"before start, {since_connect()}")
    await _write(client, bytes.fromhex("00ff"), True, wt)  # start
    await _write(client, bytes.fromhex("01ff"), True, wt)
    await request_fast_link(client, f"after start, {since_connect()}")
    # The sensor's own connection-parameter request (20 ms, latency 49) can land ~1 s after the connect, after our
    # first requests: wait until DELAYED_REREQUEST_AFTER since the connect, then ask once more.
    wait = DELAYED_REREQUEST_AFTER - (loop.time() - t_conn)
    if connect_known and wait > 0:  # without a known connect time there is nothing to wait for
        await asyncio.sleep(wait)
    await request_fast_link(client, f"delayed, {since_connect()}")
    await asyncio.sleep(0.3)


class _SlowLinkProbe:
    """Judges the throughput at the first status window after SLOW_PROBE_SECONDS of data. A slow link gets one new request for
    the fast connection parameters and another probe period; if it is still slow the flash stops, and nothing is activated
    before the end marker, so the sensor keeps its old firmware."""

    def __init__(self, t0: float) -> None:
        self.open = True
        self.asked = False
        self.t0 = t0
        self.b0 = 0

    async def check(
        self, client: GattClient, done: int, now: float, context: str, since_connect: Callable[[], str]
    ) -> None:
        if not self.open or now - self.t0 < SLOW_PROBE_SECONDS:
            return
        rate = (done - self.b0) / (now - self.t0)
        if rate >= SLOW_BLOCKS_PER_S:
            self.open = False
        elif not self.asked:
            self.asked = True
            _LOGGER.debug(
                "OTA link slow (%.1f blocks/s, below %.0f): asking for the fast connection parameters again",
                rate,
                SLOW_BLOCKS_PER_S,
            )
            await request_fast_link(client, f"slow link, {since_connect()}")
            self.t0, self.b0 = asyncio.get_running_loop().time(), done
        else:
            where = f", {context}" if context else ""
            raise OtaSlowLink(
                f"link too slow ({rate:.1f} blocks/s{where}): the flash was stopped before the end marker to save "
                "the battery, the sensor keeps its old firmware; try again later or move a proxy closer to the sensor (for a PIN sensor: pair it through a closer proxy with Reconfigure)"
            )


class _Timing:
    """Throughput bookkeeping for the DEBUG log lines: one line per status window for the first TIMING_LOG_SECONDS (the first
    one at INFO) and one per 10 % of progress."""

    def __init__(self, t_start: float, total: int, since_connect: Callable[[], str]) -> None:
        self.t_start = self.t_mark = self.t_win = t_start
        self.total = total
        self.since_connect = since_connect
        self.status_time = 0.0
        self.status_n = 0
        self.blocks_mark = self.blocks_win = 0
        self.first_window = True
        self.last_pct = -1

    def window(self, done: int, status_seconds: float, now: float) -> None:
        """A status window of ``done`` blocks in total just ended."""
        self.status_time += status_seconds
        self.status_n += 1
        n_win = done - self.blocks_win
        win_s = max(now - self.t_win, 1e-9)
        if now - self.t_start <= TIMING_LOG_SECONDS:
            # the first window at INFO (the link right after the start), the rest at DEBUG
            _LOGGER.log(
                logging.INFO if self.first_window else logging.DEBUG,
                "OTA window +%.2f s since start (%s): %s blocks in %.3f s = %.1f ms/block (%.1f blocks/s)",
                now - self.t_start,
                self.since_connect(),
                n_win,
                win_s,
                1000 * win_s / n_win,
                n_win / win_s,
            )
        self.first_window = False
        self.t_win, self.blocks_win = now, done

    def percent(self, done: int, now: float, progress: Callable[[int], None] | None) -> None:
        pct = done * 100 // self.total
        if not progress or pct == self.last_pct:
            return
        self.last_pct = pct
        progress(pct)
        if pct // 10 != (pct - 1) // 10 or pct == 100:
            blocks = done - self.blocks_mark
            _LOGGER.debug(
                "OTA %s%%: %.1f blocks/s over %.1f s; status reads %s x %.2f s (%.0f%% of the time)",
                pct,
                blocks / max(now - self.t_mark, 1e-9),
                now - self.t_mark,
                self.status_n,
                self.status_time / max(self.status_n, 1),
                100 * self.status_time / max(now - self.t_mark, 1e-9),
            )
            self.t_mark, self.blocks_mark, self.status_time, self.status_n = now, done, 0.0, 0


async def _end_transfer(
    client: GattClient,
    marker: bytes,
    wt: float,
    total: int,
    started: float,
    on_end_marker: Callable[[], None] | None = None,
) -> None:
    """Every data block has to have reached and been accepted by the device before the end marker (the status read flushes the
    queued writes); on success it then verifies the image and reboots, dropping the link."""
    loop = asyncio.get_running_loop()
    await _status(client, wt, "after the last block")
    _LOGGER.debug("All %s blocks sent and accepted after %.0f s, sending end marker", total, loop.time() - started)
    if on_end_marker is not None:
        on_end_marker()
    try:
        await _write(client, marker, False, wt)
    except OtaTimeout as err:
        # the marker may still have reached the sensor (a write without response through a proxy): not a plain failure
        raise OtaUnverified(
            "the end marker write timed out; the sensor may or may not have received it, so the flash may or may not have "
            "been applied"
        ) from err
    except Exception as err:  # noqa: BLE001 - disconnect while rebooting is expected
        _LOGGER.debug("End marker write ended with %s: %s (device rebooting?)", type(err).__name__, err)
    await _after_marker(client)
    await _release_link(client)


async def _flash(
    client: GattClient,
    fw: bytes,
    progress: Callable[[int], None] | None,
    wt: float,
    status_every: int = OTA_STATUS_EVERY,
    connected_at: float | None = None,
    context: str = "",
    on_end_marker: Callable[[], None] | None = None,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    t_conn = connected_at if connected_at is not None else loop.time()

    def since_connect() -> str:
        return f"+{loop.time() - t_conn:.2f} s since connect"

    if context:
        _LOGGER.debug("OTA link: %s", context)
    await _start_transfer(client, wt, loop, t_conn, connected_at is not None)
    total = -(-len(fw) // BLOCK)
    _LOGGER.debug(
        "Starting OTA: %s bytes, %s blocks, status every %s blocks (%s)", len(fw), total, status_every, since_connect()
    )
    t_start = loop.time()
    timing, probe = _Timing(t_start, total, since_connect), _SlowLinkProbe(t_start)
    win = status_every
    min_win = min(CONGESTED_MIN_WINDOW, status_every)
    pace = 0.0
    in_win = 0
    throttled = False

    def throttle() -> None:
        nonlocal win, pace, throttled
        pace = min(pace + CONGESTED_PACE_STEP, CONGESTED_PACE_MAX)
        win = max(min_win, win - CONGESTED_WINDOW_STEP)
        _LOGGER.log(
            logging.DEBUG if throttled else logging.INFO,
            "OTA transfer throttled (%s): status every %s blocks, %.0f ms pace",
            since_connect(),
            win,
            pace * 1000,
        )
        throttled = True

    for i, packet in ota_packets(fw):
        if i == total:
            await _end_transfer(client, packet, wt, total, t_start, on_end_marker)
            break
        if in_win and pace > 0:
            await asyncio.sleep(pace)
        if await _write(client, packet, DATA_RESPONSE, wt):
            throttle()
        in_win += 1
        if in_win < win:
            continue
        in_win = 0
        t0 = loop.time()
        if await _status(client, wt, f"at block {i}"):
            throttle()
        timing.window(i + 1, loop.time() - t0, loop.time())
        await probe.check(client, i + 1, loop.time(), context, since_connect)
        timing.percent(i + 1, loop.time(), progress)
    if progress:
        progress(100)
    return {"blocks": total, "bytes": len(fw), "seconds": round(loop.time() - t_start, 1), "status_every": win}
