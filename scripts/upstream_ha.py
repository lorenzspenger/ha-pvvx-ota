"""Pick the Home Assistant an `upstream.yml` variant has to test, and check afterwards that it is the one installed.

Usage:
    python scripts/upstream_ha.py select VARIANT   print `key=value` lines (for $GITHUB_OUTPUT): `spec` (what to pip
                                                   install over the test helper's pin, empty for none), `expect` (the
                                                   version that must then be installed, `dev` for the dev branch) and
                                                   `skip` (a reason, empty when the variant runs)
    python scripts/upstream_ha.py verify EXPECT    fail unless the installed Home Assistant is EXPECT

Variants: stable (the Home Assistant the newest test helper pins), latest (the newest release on PyPI, over the helper's
pin), beta (the newest pre-release, only while it is newer than the newest release), dev (the `dev` branch).
"""

import json
import re
import sys
import urllib.request
from importlib.metadata import version

from packaging.version import Version


def pypi_versions() -> list[Version]:
    with urllib.request.urlopen("https://pypi.org/pypi/homeassistant/json", timeout=30) as resp:  # noqa: S310
        releases = json.load(resp)["releases"]
    return sorted(Version(v) for v, files in releases.items() if files and not any(f.get("yanked") for f in files))


def select(variant: str) -> dict[str, str]:
    installed = Version(version("homeassistant"))  # what the test helper pinned
    if variant == "stable":
        return {"spec": "", "expect": str(installed), "skip": ""}
    if variant == "dev":
        return {"spec": "homeassistant @ git+https://github.com/home-assistant/core@dev", "expect": "dev", "skip": ""}
    versions = pypi_versions()
    newest_release = max(v for v in versions if not v.is_prerelease)
    if variant == "latest":
        if newest_release <= installed:
            return {"spec": "", "expect": "", "skip": f"the test helper already pins the newest release, {installed}"}
        return {"spec": f"homeassistant=={newest_release}", "expect": str(newest_release), "skip": ""}
    if variant == "beta":
        newest = max(versions)
        if not newest.is_prerelease or newest <= newest_release:
            return {
                "spec": "",
                "expect": "",
                "skip": f"no Home Assistant beta is out; the newest release is {newest_release}",
            }
        return {"spec": f"homeassistant=={newest}", "expect": str(newest), "skip": ""}
    raise SystemExit(f"unknown variant {variant!r}")


def verify(expect: str) -> None:
    if not expect:
        raise SystemExit("no expected Home Assistant version given: the selection step produced nothing")
    got = version("homeassistant")
    ok = bool(re.search(r"\.dev\d*$", got)) if expect == "dev" else Version(got) == Version(expect)
    print(f"homeassistant {got} installed, expected {expect}: {'ok' if ok else 'MISMATCH'}")
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "select":
        chosen = select(sys.argv[2])
        if not chosen["skip"] and not chosen["expect"]:
            raise SystemExit(f"selection for {sys.argv[2]!r} is neither a version nor a skip: {chosen}")
        for key, value in chosen.items():
            print(f"{key}={value}")
    elif len(sys.argv) == 3 and sys.argv[1] == "verify":
        verify(sys.argv[2])
    else:
        raise SystemExit(__doc__)
