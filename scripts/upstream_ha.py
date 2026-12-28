"""Pick the Home Assistant an `upstream.yml` variant has to test, and check afterwards that it is the one installed.

Usage:
    python scripts/upstream_ha.py select VARIANT   print `key=value` lines (for $GITHUB_OUTPUT): `spec` (the
                                                   pip requirement of the test package), `pre` (`--pre` when it is a
                                                   pre-release), `override` (a Home Assistant to install first, for
                                                   dev only), `expect` (the version that must then be installed, `dev`
                                                   for the dev branch) and `skip` (a reason, empty when the variant runs)
    python scripts/upstream_ha.py verify EXPECT    fail unless the installed Home Assistant is EXPECT
    python scripts/upstream_ha.py manifest-requirement COMPONENT NAME
                                                   print the requirement NAME (e.g. `dbus-fast==5.2.0`) from the
                                                   installed Home Assistant's manifest of COMPONENT

The test package is `pytest-homeassistant` from Home Assistant core: its version is the Home Assistant version, and with
its `bluetooth` extra it pins the Bluetooth libraries that release ships (plus `dbus-fast`, which the workflow adds). The
combination is therefore always one a real install has. Nothing is installed over those pins.

Variants: stable (the newest release), beta (the newest pre-release, only while it is newer than the newest release),
dev (the `dev` branch of Home Assistant with the test package of the same branch).
"""

import json
import re
import sys
import urllib.request
from importlib.metadata import version

from packaging.version import Version

PACKAGE = "pytest-homeassistant[bluetooth]"
CORE = "git+https://github.com/home-assistant/core"


def pypi_versions(package: str = "pytest-homeassistant") -> list[Version]:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=30) as resp:  # noqa: S310
        releases = json.load(resp)["releases"]
    return sorted(Version(v) for v, files in releases.items() if files and not any(f.get("yanked") for f in files))


def select(variant: str) -> dict[str, str]:
    versions = [v for v in pypi_versions() if v >= Version("2026.11")]  # 0.1.x were placeholders
    newest_release = max(v for v in versions if not v.is_prerelease)
    plain = {"pre": "", "override": ""}
    if variant == "stable":
        return {"spec": f"{PACKAGE}=={newest_release}", "expect": str(newest_release), "skip": "", **plain}
    if variant == "dev":
        return {
            "spec": f"{PACKAGE} @ {CORE}@dev#subdirectory=packages/pytest-homeassistant",
            "pre": "",
            "override": f"homeassistant @ {CORE}@dev",
            "expect": "dev",
            "skip": "",
        }
    if variant == "beta":
        newest = max(versions)
        if not newest.is_prerelease or newest <= newest_release:
            return {
                "spec": "",
                "expect": "",
                "skip": f"no Home Assistant beta is out; the newest release is {newest_release}",
                **plain,
            }
        return {"spec": f"{PACKAGE}=={newest}", "pre": "--pre", "expect": str(newest), "skip": "", "override": ""}
    raise SystemExit(f"unknown variant {variant!r}")


def verify(expect: str) -> None:
    if not expect:
        raise SystemExit("no expected Home Assistant version given: the selection step produced nothing")
    got = version("homeassistant")
    ok = bool(re.search(r"\.dev\d*$", got)) if expect == "dev" else Version(got) == Version(expect)
    print(f"homeassistant {got} installed, expected {expect}: {'ok' if ok else 'MISMATCH'}")
    if not ok:
        raise SystemExit(1)


def manifest_requirement(component: str, name: str) -> str:
    """The pinned requirement `name` of an installed Home Assistant component (its manifest.json)."""
    from importlib.util import find_spec
    from pathlib import Path

    spec = find_spec("homeassistant")
    if spec is None or not spec.origin:
        raise SystemExit("homeassistant is not installed")
    manifest = Path(spec.origin).parent / "components" / component / "manifest.json"
    for req in json.loads(manifest.read_text())["requirements"]:
        if re.split(r"[=<>~! ;\[]", req, maxsplit=1)[0].lower() == name.lower():
            return req
    raise SystemExit(f"{component}'s manifest has no requirement {name!r}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "select":
        chosen = select(sys.argv[2])
        if not chosen["skip"] and not chosen["expect"]:
            raise SystemExit(f"selection for {sys.argv[2]!r} is neither a version nor a skip: {chosen}")
        for key, value in chosen.items():
            print(f"{key}={value}")
    elif len(sys.argv) == 3 and sys.argv[1] == "verify":
        verify(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == "manifest-requirement":
        print(manifest_requirement(sys.argv[2], sys.argv[3]))
    else:
        raise SystemExit(__doc__)
