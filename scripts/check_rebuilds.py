"""Has pvvx rebuilt the newest verified release? Compare the images on pvvx's master with the pinned ones.

Usage: python scripts/check_rebuilds.py

pvvx rebuilds images under the same version number and file name, so only the SHA-256 tells. For every board with a pinned
image of the newest verified release, the image pvvx publishes now is downloaded and compared (nothing is written or kept).
Boards in pvvx's list that have no pinned image of that release are named as well; they do not fail the check.

A board that is held on an earlier commit than its release's (see the generator) is expected to differ and does not fail
the check, until pvvx's image carries the board's own device byte again: then it may be worth pinning.

Exit status: 0 nothing differs; 1 at least one image differs or is no longer published; 2 GitHub could not be reached, so
(part of) the comparison did not happen and nothing differed in the rest. docs/release-checklist.md says what to do then.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "custom_components/pvvx_ota/firmware_versions.py"
SAME, DIFFERS, UNREACHABLE = 0, 1, 2
ATTEMPTS = 3
RETRY_WAIT = 5.0  # seconds


class NotPublished(Exception):
    """GitHub answered: there is no such file."""


class Unreachable(Exception):
    """No answer to the question: network error, rate limit or server error."""


def load_table(path: Path = TABLE) -> ModuleType:
    """The generated table on its own: importing the package would need Home Assistant."""
    spec = importlib.util.spec_from_file_location("pvvx_firmware_versions", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fetch(url: str) -> bytes:
    why = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_WAIT)
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return bytes(resp.read())
        except urllib.error.HTTPError as err:
            if err.code == 404:
                raise NotPublished(url) from err
            why = f"HTTP {err.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            why = str(err)
    raise Unreachable(f"{url}: {why}")


def check(table: ModuleType, get: Callable[[str], bytes]) -> tuple[int, list[str]]:
    """(exit status, report lines, the first one the result in one line). ``get`` returns a file's bytes or raises
    NotPublished / Unreachable."""
    version = max(table.IMAGES)
    name = f"{version >> 4}.{version & 15}"
    base = f"https://raw.githubusercontent.com/{table.REPO}/master/"
    differs: list[str] = []
    unreachable: list[str] = []
    held: list[str] = []
    notes: list[str] = []
    boards = table.IMAGES[version]
    for board, entry in boards.items():
        try:
            fw = get(f"{base}bin/{board}_v{version:02x}.bin")
        except NotPublished:
            differs.append(f"{board}: no longer published")
        except Unreachable as err:
            unreachable.append(f"{board}: {err}")
        else:
            if hashlib.sha256(fw).hexdigest() == entry[0]:
                continue
            what = f"{board}: another build ({len(fw)} bytes, pinned {entry[1]} bytes)"
            if len(entry) > 2 and fw[0x14:0x15] != bytes([table.DEVICE_BYTE[board]]):
                held.append(board)
                notes.append(f"{what}, held on an earlier one: pvvx's image still has another board's device byte.")
            else:
                differs.append(what)
    compared = len(unreachable) < len(boards)  # boards only; pvvx's list comes on top
    try:
        catalog = json.loads(get(base + "firmware.json"))
        listed = [m[1] for path in catalog["custom"] if (m := re.fullmatch(r"bin/(.+?)_v[0-9a-f]{2}\.bin", path))]
        if catalog["version"] != version:
            new = int(catalog["version"])
            notes.append(f"pvvx's current release is V{new >> 4}.{new & 15}, the newest verified one is V{name}.")
        unpinned = sorted(set(listed) - set(boards))
        if unpinned:
            notes.append(f"Listed by pvvx without a pinned V{name} image: {', '.join(unpinned)}.")
    except Unreachable as err:
        unreachable.append(f"firmware.json: {err}")
    except (NotPublished, KeyError, TypeError, ValueError) as err:
        notes.append(f"pvvx's firmware.json could not be read: {err!r}")

    if differs:
        head = f"V{name}: {len(differs)} of {len(boards)} boards differ from the pinned build."
    elif not unreachable and held:
        head = f"V{name}: nothing new. Held on an earlier build and published differently: {', '.join(held)}."
    elif not unreachable:
        head = f"V{name}: all {len(boards)} pinned images are the ones pvvx publishes now."
    elif compared:
        head = f"V{name}: incomplete, {len(unreachable)} file(s) could not be fetched; nothing new in the rest."
    else:
        head = f"V{name}: GitHub could not be reached, no image was compared."
    lines = [head, *(f"- {x}" for x in differs)]
    if unreachable:
        lines.append("Not compared, GitHub could not be reached:")
        lines += [f"- {x}" for x in unreachable]
    lines += notes
    return DIFFERS if differs else UNREACHABLE if unreachable else SAME, lines


def main(get: Callable[[str], bytes] = fetch) -> int:
    status, lines = check(load_table(), get)
    report = "\n".join(lines)
    print(report)
    if status == DIFFERS:
        print(f"::error title=pvvx rebuilt the firmware::{lines[0]}")
    elif status == UNREACHABLE:
        print(f"::error title=Rebuild check incomplete::{lines[0]} Run the workflow again.")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
