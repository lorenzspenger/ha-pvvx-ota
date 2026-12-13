"""Comfort parameters: the temperature and humidity range of the smiley (command 0x20, no Home Assistant imports).

pvvx ``CMD_ID_COMFORT`` = 0x20: read = the command id alone, write = the id and 8 bytes, reply = the id and the 8 bytes now held in
RAM. The 8 bytes are ``scomfort_t { s16 t[2]; u16 h[2]; }`` little endian, in 0.01 degC and 0.01 %: lowest and highest comfortable
temperature, lowest and highest comfortable humidity. The command, the struct and the default ``{2100, 2600}, {3000, 6000}`` are the
same in every version from 4.2 to 5.9 (docs/carry-remaining-research.md). A board without a screen (and, from 4.8, without
``SERVICE_SCREEN``) answers ``0x20 0xFF``. The firmware does not validate the values; an exact 8 byte write is safe in every version
(versions up to 5.1 mishandle a longer payload).
"""

from __future__ import annotations

import struct

CMD_COMFORT = 0x20
MIN_VERSION = 0x42  # the oldest version the integration verifies; the command is unchanged from there on
LEN = 8
DEFAULT = struct.pack("<hhHH", 2100, 2600, 3000, 6000)  # what a sensor holds after the EEPROM was erased


class ComfortError(Exception):
    """The reply to the comfort command carries no parameters (a board without a screen answers ``0x20 0xFF``)."""


def build_read() -> bytes:
    return bytes([CMD_COMFORT])


def build_write(params: bytes) -> bytes:
    if len(params) != LEN:
        raise ComfortError("comfort parameters are 8 bytes")
    return bytes([CMD_COMFORT]) + params


def parse(reply: bytes) -> bytes:
    """The 8 parameter bytes of a reply."""
    if len(reply) < 1 + LEN or reply[0] != CMD_COMFORT:
        raise ComfortError("the sensor reports no comfort parameters")
    return bytes(reply[1 : 1 + LEN])


def limits(params: bytes) -> tuple[str, str, str, str]:
    """Lowest and highest temperature (degC), lowest and highest humidity (%), formatted for a repair text."""
    t_lo, t_hi, h_lo, h_hi = struct.unpack("<hhHH", params)
    return f"{t_lo / 100:.2f}", f"{t_hi / 100:.2f}", f"{h_lo / 100:.2f}", f"{h_hi / 100:.2f}"
