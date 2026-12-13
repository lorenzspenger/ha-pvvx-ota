"""The board byte in the image header (0x14) is checked for every image that is flashed, not only pinned ones."""

import logging
from unittest.mock import patch

import pytest

from custom_components.pvvx_ota import firmware_versions as fv
from custom_components.pvvx_ota.firmware import FirmwareError, FirmwareSource, check_header_board, check_local_image

from .test_ota import image

ATC, CGG1 = 0x0A, 0x02


def test_match_mismatch_and_the_versions_that_are_not_checked():
    check_header_board(image(device_byte=ATC), "ATC", 0x59)
    with pytest.raises(FirmwareError, match="not that of board ATC"):
        check_header_board(image(device_byte=CGG1), "ATC", 0x59)
    check_header_board(image(device_byte=CGG1), "ATC", 0x46)  # before 4.7 the byte means something else
    check_header_board(image(device_byte=CGG1), "ATC", None)  # no version known


def test_a_board_without_a_table_entry_is_allowed_and_logged(caplog):
    caplog.set_level(logging.INFO)
    check_header_board(image(device_byte=0x77), "NEWBOARD", 0x5A)
    assert "NEWBOARD is not in the device byte table" in caplog.text


def test_every_table_board_accepts_only_its_own_byte():
    for board, byte in fv.DEVICE_BYTE.items():
        check_header_board(image(device_byte=byte), board, 0x59)
        with pytest.raises(FirmwareError):
            check_header_board(image(device_byte=(byte + 1) & 0xFF), board, 0x59)


def test_local_file_header_is_checked_against_the_device_board():
    check_local_image(image(device_byte=ATC), "ATC_v59.bin", "ATC")
    with pytest.raises(FirmwareError, match="not that of board ATC"):
        check_local_image(image(device_byte=CGG1), "ATC_v59.bin", "ATC")  # right name, other board inside
    check_local_image(image(device_byte=CGG1), "ATC_v46.bin", "ATC")  # old release: not checked
    check_local_image(image(device_byte=CGG1), "ATC_v59.bin", None)  # skip_board_check waives it
    check_local_image(image(device_byte=0x77), "NEWBOARD_v59.bin", "NEWBOARD")  # unknown byte: allowed


class _Resp:
    def __init__(self, fw):
        self.fw = fw
        self.content = self

    async def iter_chunked(self, n):
        yield self.fw

    def raise_for_status(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, fw):
        self.fw = fw

    def get(self, *a, **k):
        return _Resp(self.fw)


async def test_catalog_download_checks_the_header_for_latest_and_beta_images():
    good, bad = image(device_byte=ATC), image(device_byte=CGG1)
    for path in ("bin/ATC_v59.bin", "bin/ATC_v5a.bin"):  # latest and beta share this path
        assert await FirmwareSource(_Session(good)).async_download(path, "ATC", 0x59) == good
        with pytest.raises(FirmwareError, match="not that of board ATC"):
            await FirmwareSource(_Session(bad)).async_download(path, "ATC", 0x59)
    # without a board nothing is compared (callers that only fetch)
    assert await FirmwareSource(_Session(bad)).async_download("bin/ATC_v59.bin") == bad
    with patch.dict(fv.DEVICE_BYTE, clear=False):
        assert await FirmwareSource(_Session(bad)).async_download("bin/ATC_v46.bin", "ATC", 0x46) == bad
