"""A malformed or partial firmware.json (live or stored): a clear FirmwareError, never a crash, and a good catalog survives."""

import json
from types import SimpleNamespace

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.pvvx_ota.firmware import (
    STORAGE_KEY,
    STORAGE_VERSION,
    FirmwareError,
    FirmwareSource,
    parse_catalog,
)

GOOD = {
    "version": 89,
    "custom": ["bin/ATC_v59.bin", "?", "bin/MHO_C401N_v59.bin"],
    "betaver": 90,
    "betafw": ["", "", ""],
}


class Resp:
    """One response: a decoded body, or an error raised while reading it."""

    def __init__(self, body=None, read_error=None, status_error=None):
        self.body, self.read_error, self.status_error = body, read_error, status_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_error:
            raise self.status_error

    async def json(self, content_type=None):
        if self.read_error:
            raise self.read_error
        return self.body


class Net:
    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def get(self, url, **kw):
        self.calls += 1
        return self.resp


REQUEST = SimpleNamespace(real_url="https://raw.githubusercontent.com/pvvx/ATC_MiThermometer/master/firmware.json")


def decode_error(text):
    try:
        json.loads(text)
    except json.JSONDecodeError as err:
        return err
    raise AssertionError("valid JSON")


MALFORMED_BODIES = {
    "list": [],
    "null": None,
    "string": "<html>rate limited</html>",
    "empty object": {},
    "version missing": {"custom": ["bin/ATC_v59.bin"]},
    "custom missing": {"version": 89},
    "version not a number": {"version": "latest", "custom": ["bin/ATC_v59.bin"]},
    "version null": {"version": None, "custom": ["bin/ATC_v59.bin"]},
    "custom null": {"version": 89, "custom": None},
    "custom a number": {"version": 89, "custom": 5},
    "betaver not a number": {"version": 89, "custom": ["bin/ATC_v59.bin"], "betaver": "soon"},
    "betaver null": {"version": 89, "custom": ["bin/ATC_v59.bin"], "betaver": None},
}


@pytest.mark.parametrize("body", MALFORMED_BODIES.values(), ids=MALFORMED_BODIES.keys())
async def test_a_malformed_catalog_is_a_clear_error_when_there_is_no_other(body):
    net = Net(Resp(body))
    with pytest.raises(FirmwareError, match="cannot fetch firmware list: unexpected firmware.json format"):
        await FirmwareSource(net).async_catalog()
    assert net.calls == 1


@pytest.mark.parametrize("body", MALFORMED_BODIES.values(), ids=MALFORMED_BODIES.keys())
async def test_a_malformed_refresh_keeps_the_catalog_that_is_known(body):
    src = FirmwareSource(Net(Resp(GOOD)))
    assert (await src.async_catalog()).version == 89
    src._fetched = src._attempted = float("-inf")  # due for a refresh
    src._session = Net(Resp(body))
    assert (await src.async_catalog()).version == 89  # not replaced, not raised
    assert src._session.calls == 1 and src._failures == 1
    assert src._catalog_raw == GOOD  # and what is stored later is the good copy, not the bad body


@pytest.mark.parametrize(
    "resp",
    [
        Resp(read_error=decode_error('{"version": 89, "custom": ["bin/ATC')),  # cut off in the middle
        Resp(read_error=decode_error("")),  # empty body
        Resp(read_error=aiohttp.ContentTypeError(REQUEST, (), message="not json")),  # the strict-content-type error
        Resp(read_error=TimeoutError()),  # the body stalls
        Resp(read_error=aiohttp.ClientPayloadError("Response payload is not completed")),  # connection cut mid-body
        Resp(status_error=aiohttp.ClientResponseError(REQUEST, (), status=503)),
    ],
    ids=["truncated", "empty", "content-type", "stalled", "payload cut", "http 503"],
)
async def test_a_body_that_cannot_be_read_is_reported_or_ignored_like_any_fetch_failure(resp):
    with pytest.raises(FirmwareError, match="cannot fetch firmware list"):
        await FirmwareSource(Net(resp)).async_catalog()
    src = FirmwareSource(Net(Resp(GOOD)))
    await src.async_catalog()
    src._fetched = src._attempted = float("-inf")
    src._session = Net(resp)
    assert (await src.async_catalog()).version == 89


@pytest.mark.xfail(
    strict=True,
    reason="BUG firmware.py parse_catalog: int(float('inf')) raises OverflowError, which neither parse_catalog nor "
    "async_catalog catches (json.loads accepts 1e999 as inf), so the update check dies with a raw OverflowError",
)
async def test_an_infinite_version_is_a_firmware_error_not_an_overflow():
    with pytest.raises(FirmwareError):
        await FirmwareSource(Net(Resp({"version": float("inf"), "custom": ["bin/ATC_v59.bin"]}))).async_catalog()


def test_a_partial_catalog_parses_with_what_it_has():
    only_stable = parse_catalog({"version": 89, "custom": ["bin/ATC_v59.bin"]})
    assert only_stable.beta is None and only_stable.beta_images == ()
    assert only_stable.beta_source_for(0) == (None, "no beta firmware is published")
    beta_without_images = parse_catalog({"version": 89, "custom": ["bin/ATC_v59.bin"], "betaver": 90})
    assert beta_without_images.beta_source_for(0) == (None, "no beta firmware for this hardware")
    not_a_list = parse_catalog({"version": 89, "custom": ["bin/ATC_v59.bin"], "betaver": 90, "betafw": "x"})
    assert not_a_list.beta_images == ()  # a betafw that is not a list is ignored, the stable list still works
    assert not_a_list.image_for(0) == "bin/ATC_v59.bin"


def test_entries_of_a_partial_catalog_are_refused_one_by_one():
    catalog = parse_catalog(GOOD)
    assert catalog.image_for(0) == "bin/ATC_v59.bin"
    with pytest.raises(FirmwareError, match="no BLE image for hardware id 1"):
        catalog.image_for(1)  # "?" : the web flasher only
    for hw in (None, -1, 3, 99):
        with pytest.raises(FirmwareError, match="unknown hardware id"):
            catalog.image_for(hw)  # not in the list at all
    assert catalog.beta_source_for(2) == (None, "no beta firmware for this hardware")  # an empty entry
    assert catalog.beta_source_for(7) == (None, "no beta firmware for this hardware")  # beyond the list
    hostile = parse_catalog({**GOOD, "betafw": ["../../evil.bin", "http://evil.example/x.bin", "bin/ATC_v59.bin"]})
    assert hostile.beta_source_for(0)[1] == "the beta image location is not an allowed pvvx GitHub address"
    assert hostile.beta_source_for(1)[1] == "the beta image location is not an allowed pvvx GitHub address"
    assert hostile.beta_source_for(2) == ("bin/ATC_v59.bin", None)


STORED_BAD = {
    "catalog not a dict": {"catalog": "x", "fetched": 1.0},
    "catalog partial": {"catalog": {"version": 89}, "fetched": 1.0},
    "fetched missing": {"catalog": GOOD},
    "fetched not a number": {"catalog": GOOD, "fetched": "yesterday"},
    "history not a dict": {"catalog": GOOD, "fetched": 1.0, "history": [1, 2]},
    "history key not a number": {"catalog": GOOD, "fetched": 1.0, "history": {"x": "notes"}, "history_fetched": 1.0},
    "history_fetched missing": {"catalog": GOOD, "fetched": 1.0, "history": {"89": "notes"}},
}


@pytest.mark.parametrize("data", STORED_BAD.values(), ids=STORED_BAD.keys())
async def test_a_damaged_stored_copy_never_stops_the_live_fetch(hass: HomeAssistant, hass_storage, data):
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "key": STORAGE_KEY, "data": data}
    src = FirmwareSource(Net(Resp(GOOD)), Store(hass, STORAGE_VERSION, STORAGE_KEY))
    catalog = await src.async_catalog()
    assert catalog.version == 89 and src.summary()["source"] == "live"


@pytest.mark.parametrize("data", [[], "garbage", 5, None], ids=["list", "string", "number", "none"])
async def test_a_stored_copy_that_is_not_a_mapping_is_ignored(hass: HomeAssistant, hass_storage, data):
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "key": STORAGE_KEY, "data": data}
    src = FirmwareSource(Net(Resp(GOOD)), Store(hass, STORAGE_VERSION, STORAGE_KEY))
    assert (await src.async_catalog()).version == 89
