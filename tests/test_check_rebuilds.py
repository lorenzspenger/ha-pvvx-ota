"""scripts/check_rebuilds.py: the same build, a rebuilt one, a removed one, and GitHub not reachable."""

import hashlib
import importlib.util
import json
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import custom_components.pvvx_ota  # noqa: F401 - the autouse fixtures patch it, also when this file runs alone

SCRIPT = Path(__file__).parent.parent / "scripts/check_rebuilds.py"
_spec = importlib.util.spec_from_file_location("check_rebuilds", SCRIPT)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def entry(fw: bytes):
    return (hashlib.sha256(fw).hexdigest(), len(fw))


TABLE = SimpleNamespace(
    REPO="pvvx/ATC_MiThermometer",
    IMAGES={0x58: {"OLD": entry(b"old")}, 0x59: {"ATC": entry(b"atc"), "CGG1": entry(b"cgg1")}},
)
CATALOG = json.dumps({"version": 0x59, "custom": ["bin/ATC_v59.bin", "?", "bin/CGG1_v59.bin"]}).encode()
NOT_PUBLISHED, UNREACHABLE = script.NotPublished, script.Unreachable


def github(**files):
    """A `get` serving ATC, CGG1 and firmware.json; an exception class as content is raised."""
    content = {"ATC_v59.bin": b"atc", "CGG1_v59.bin": b"cgg1", "firmware.json": CATALOG} | {
        {"atc": "ATC_v59.bin", "cgg1": "CGG1_v59.bin", "catalog": "firmware.json"}[k]: v for k, v in files.items()
    }
    urls = []

    def get(url):
        urls.append(url)
        value = content[url.rsplit("/", 1)[1]]
        if isinstance(value, type):
            raise value(url)
        return value

    get.urls = urls
    return get


def test_the_same_builds_pass():
    get = github()
    status, lines = script.check(TABLE, get)
    assert status == script.SAME and "all 2 pinned images" in lines[0]
    assert all(u.startswith("https://raw.githubusercontent.com/pvvx/ATC_MiThermometer/master/") for u in get.urls)
    assert not any("OLD" in u for u in get.urls)  # only the newest verified release


@pytest.mark.parametrize(
    ("changed", "text"),
    [({"cgg1": b"rebuilt"}, "CGG1: another build"), ({"cgg1": NOT_PUBLISHED}, "CGG1: no longer published")],
)
def test_a_differing_board_is_listed(changed, text):
    status, lines = script.check(TABLE, github(**changed))
    assert status == script.DIFFERS and "1 of 2 boards differ" in lines[0]
    assert text in "\n".join(lines) and "ATC:" not in "\n".join(lines)


@pytest.mark.parametrize("name", ["cgg1", "catalog"])
def test_unreachable_is_not_a_difference(name):
    status, lines = script.check(TABLE, github(**{name: UNREACHABLE}))
    report = "\n".join(lines)
    assert status == script.UNREACHABLE and "GitHub could not be reached:" in report and "another build" not in report


def test_a_difference_wins_over_an_unreachable_file():
    status, lines = script.check(TABLE, github(atc=b"rebuilt", cgg1=UNREACHABLE))
    report = "\n".join(lines)
    assert status == script.DIFFERS and "ATC: another build" in report and "GitHub could not be reached:" in report


def test_boards_without_a_pin_and_a_newer_release_are_named_but_do_not_fail():
    catalog = json.dumps({"version": 0x60, "custom": ["bin/ATC_v60.bin", "bin/NEW_v60.bin"]}).encode()
    status, lines = script.check(TABLE, github(catalog=catalog))
    assert status == script.SAME
    assert "pvvx's current release is V6.0" in "\n".join(lines) and "image: NEW." in "\n".join(lines)


@pytest.mark.parametrize("catalog", [b"not json", b"{}", NOT_PUBLISHED])
def test_an_unreadable_list_is_named(catalog):
    status, lines = script.check(TABLE, github(catalog=catalog))
    assert status == script.SAME and "firmware.json could not be read" in lines[-1]


def test_the_real_table_loads():
    table = script.load_table()
    assert max(table.IMAGES) == 0x59 and "ATC" in table.IMAGES[0x59]


@pytest.mark.parametrize(
    ("status", "annotation"),
    [(0, None), (1, "::error title=pvvx rebuilt"), (2, "::error title=Rebuild check incomplete")],
)
def test_main_reports(capsys, tmp_path, monkeypatch, status, annotation):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    with patch.object(script, "check", return_value=(status, ["first line"])):
        assert script.main(lambda url: b"") == status
    out = capsys.readouterr().out
    assert (annotation in out) if annotation else "::error" not in out
    assert summary.read_text() == "first line\n"


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", Message(), None)


@pytest.mark.parametrize(
    ("error", "raised", "tries"),
    [
        (http_error(404), NOT_PUBLISHED, 1),
        (http_error(429), UNREACHABLE, 3),
        (http_error(503), UNREACHABLE, 3),
        (urllib.error.URLError("no route"), UNREACHABLE, 3),
        (TimeoutError(), UNREACHABLE, 3),
    ],
)
def test_fetch_tells_missing_from_unreachable(monkeypatch, error, raised, tries):
    monkeypatch.setattr(script, "RETRY_WAIT", 0)
    with patch.object(script.urllib.request, "urlopen", side_effect=error) as urlopen:
        with pytest.raises(raised):
            script.fetch("https://example.invalid/x")
    assert urlopen.call_count == tries


def test_fetch_returns_the_bytes():
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"data"

    with patch.object(script.urllib.request, "urlopen", return_value=Response()):
        assert script.fetch("https://example.invalid/x") == b"data"


@pytest.mark.parametrize(
    ("unreachable", "headline"),
    [
        (("atc", "cgg1"), "no image was compared"),
        (("atc",), "incomplete, 1 file(s) could not be fetched"),
        (("catalog",), "incomplete, 1 file(s) could not be fetched"),
    ],
)
def test_the_headline_says_how_much_was_not_compared(unreachable, headline):
    status, lines = script.check(TABLE, github(**{name: UNREACHABLE for name in unreachable}))
    assert status == script.UNREACHABLE and headline in lines[0]


@pytest.mark.parametrize(("device_byte", "expected"), [(0x02, script.SAME), (0x07, script.DIFFERS)])
def test_a_held_back_board_fails_only_once_pvvx_builds_it_for_the_right_board(device_byte, expected):
    table = SimpleNamespace(
        REPO=TABLE.REPO,
        DEVICE_BYTE={"ATC": 0x07},
        IMAGES={0x59: {"ATC": (*entry(b"old"), "0" * 40)}},
    )
    current = bytes(0x14) + bytes([device_byte]) + b"new"
    status, lines = script.check(table, github(atc=current))
    report = "\n".join(lines)
    assert status == expected and "ATC: another build" in report and "all 1 pinned" not in report
    assert ("held on an earlier one" in report) is (expected == script.SAME)


def test_a_held_back_board_with_the_pinned_build_says_nothing():
    table = SimpleNamespace(REPO=TABLE.REPO, DEVICE_BYTE={}, IMAGES={0x59: {"ATC": (*entry(b"atc"), "0" * 40)}})
    status, lines = script.check(table, github())
    assert status == script.SAME and "held" not in "\n".join(lines).lower()


def test_an_incomplete_run_does_not_claim_that_nothing_differs_when_a_held_back_board_does():
    table = SimpleNamespace(
        REPO=TABLE.REPO,
        DEVICE_BYTE={"ATC": 0x07},
        IMAGES={0x59: {"ATC": (*entry(b"old"), "0" * 40), "CGG1": entry(b"cgg1")}},
    )
    status, lines = script.check(table, github(atc=bytes(0x15) + b"new", cgg1=UNREACHABLE))
    assert status == script.UNREACHABLE and "nothing new in the rest" in lines[0]
