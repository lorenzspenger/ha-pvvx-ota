"""Device id and services bitmap (command 0x00, no Home Assistant imports).

Verified in pvvx ``src/cmd_parser.c`` (``cmd == CMD_ID_DEV_ID``) and ``struct dev_id_t`` in ``src/cmd_parser.h``: the reply is the
request id ``0x00`` followed by ``revision u8, hw_version u16, sw_version u16 (BCD), dev_spec_data u16, services u32, bsensors u32``
(little endian, 16 bytes in all). ``services`` is ``DEV_SERVICES`` of ``src/app_config.h`` (``SERVICE_*``). That layout, with
``SERVICE_TIME_ADJUST`` at bit 12, exists from firmware 4.7 (commit "Reorganize: DEV_SERVICES"); before it bits 12 and up were reserved,
so the bitmap is trusted only from BITMAP_MIN_VERSION. ``SERVICE_TIME_ADJUST`` is what makes the 0x23 reply carry ``last_set`` and
adds command 0x24 (the tick step, see clock.py); the MJWSD05MMC, LYWSD02MMC and MJWSD07MMC are built without it.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

from .const import CONF_CLOCK_LAST_SET, CONF_SERVICES, CONF_VERSION

CMD_DEV_ID = 0x00
BITMAP_MIN_VERSION = 0x47  # firmware 4.7: the services bitmap has its final layout

SERVICE_SCREEN = 0x00000020
SERVICE_TIME_ADJUST = 0x00001000

SERVICE_NAMES: dict[int, str] = {  # SERVICE_* of src/app_config.h
    0x00000001: "ota",
    0x00000002: "ota_ext",
    0x00000004: "pincode",
    0x00000008: "bindkey",
    0x00000010: "history",
    0x00000020: "screen",
    0x00000040: "le_lr",
    0x00000080: "ths",
    0x00000100: "rds",
    0x00000200: "key",
    0x00000400: "outs",
    0x00000800: "ins",
    0x00001000: "time_adjust",
    0x00002000: "hard_clock",
    0x00004000: "th_trg",
    0x00008000: "led",
    0x00010000: "mi_keys",
    0x00020000: "pressure",
    0x00040000: "18b20",
    0x00080000: "ius",
    0x00100000: "plm",
    0x00200000: "button",
    0x00400000: "findmy",
    0x00800000: "scantim",
    0x01000000: "zigbee",
    0x02000000: "pir",
    0x04000000: "illumi",
    0x08000000: "co2",
    0x80000000: "extended",
}

_HEAD = struct.Struct("<BBHHHI")  # pid, revision, hw_version, sw_version, dev_spec_data, services (12 bytes)


class ServicesError(Exception):
    """Unusable reply."""


@dataclass(frozen=True)
class DeviceId:
    revision: int
    hw_version: int
    sw_version: int
    dev_spec_data: int
    services: int
    bsensors: int | None  # absent in a shorter reply


def parse(reply: bytes) -> DeviceId:
    if len(reply) < _HEAD.size or reply[0] != CMD_DEV_ID:
        raise ServicesError("unexpected reply to the device id command")
    _, revision, hw, sw, spec, services = _HEAD.unpack_from(reply)
    bsensors = struct.unpack_from("<I", reply, _HEAD.size)[0] if len(reply) >= _HEAD.size + 4 else None
    return DeviceId(revision, hw, sw, spec, services, bsensors)


def service_names(services: int) -> list[str]:
    """The names of the bits that are set (unknown bits as ``bit<N>``)."""
    names = [name for bit, name in SERVICE_NAMES.items() if services & bit]
    known = sum(SERVICE_NAMES)
    names += [f"bit{n}" for n in range(32) if services & ~known & (1 << n)]
    return names


def _stored_bitmap(entry: Any) -> int | None:
    """The services bitmap when it was read for the firmware version the entry has now (and that is from BITMAP_MIN_VERSION)."""
    data = entry.data
    stored = data.get(CONF_SERVICES)
    if (
        isinstance(stored, dict)
        and isinstance(stored.get("bitmap"), int)
        and isinstance(stored.get("version"), int)
        and stored["version"] >= BITMAP_MIN_VERSION
        and stored["version"] == data.get(CONF_VERSION)
    ):
        bitmap: int = stored["bitmap"]
        return bitmap
    return None


def has_screen(entry: Any) -> bool | None:
    """Whether the firmware reports a screen (``SERVICE_SCREEN``), from the services bitmap. None: not known (not read yet,
    older firmware, a failed 0x00 read)."""
    bitmap = _stored_bitmap(entry)
    return None if bitmap is None else bool(bitmap & SERVICE_SCREEN)


def has_time_adjust(entry: Any) -> bool | None:
    """Whether the board has the time-adjust service (0x23 reply with ``last_set``, command 0x24): from the services bitmap when
    it was read for the firmware version the entry has now (and that is from BITMAP_MIN_VERSION), else from whether a clock reply
    ever carried ``last_set`` (older firmware, a failed 0x00 read). None: not known yet."""
    bitmap = _stored_bitmap(entry)
    if bitmap is not None:
        return bool(bitmap & SERVICE_TIME_ADJUST)
    reply = entry.data.get(CONF_CLOCK_LAST_SET)
    return reply if isinstance(reply, bool) else None
