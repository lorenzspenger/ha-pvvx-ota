"""Build what a GitHub release needs: the ZIP HACS installs and the release notes.

Usage:
    python scripts/build_release.py zip [--ref HEAD] [--output pvvx_ota.zip]
    python scripts/build_release.py notes v0.28.0-beta.1
    python scripts/build_release.py plan v0.28.0-beta.1 < releases.jsonl

The ZIP holds the files git tracks in custom_components/pvvx_ota at the given commit, at the top level of the archive: with
`zip_release` in hacs.json, HACS and Home Assistant's Marketplace extract it straight into custom_components/pvvx_ota. The
files are read from git, not from the working tree, so nothing untracked or uncommitted gets in. Order, timestamps and
permissions are fixed, so the same commit gives the same bytes (with the same zlib).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "custom_components/pvvx_ota"
ZIP_NAME = "pvvx_ota.zip"  # hacs.json `filename` must say the same
_TIMESTAMP = (1980, 1, 1, 0, 0, 0)  # the earliest a ZIP can hold
_FILE_MODES = {"100644", "100755"}


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def tracked_files(ref: str, root: Path = ROOT) -> list[tuple[str, str]]:
    """(path inside the integration folder, blob id) of every file the commit holds there, sorted by path."""
    listing = _git(root, "ls-tree", "-r", "-z", "--full-tree", ref, "--", SOURCE).decode()
    files = []
    for entry in filter(None, listing.split("\0")):
        info, path = entry.split("\t", 1)
        mode, kind, blob = info.split()
        if kind != "blob" or mode not in _FILE_MODES:
            raise ValueError(f"{path} is not a regular file (mode {mode}), it can not go into the ZIP")
        files.append((path.removeprefix(f"{SOURCE}/"), blob))
    if not any(name == "manifest.json" for name, _ in files):
        raise ValueError(f"{ref} has no {SOURCE}/manifest.json")
    return sorted(files)


def build_zip(output: Path, ref: str = "HEAD", root: Path = ROOT) -> list[str]:
    """Write the ZIP of the commit's integration folder and return the names in it."""
    files = tracked_files(ref, root)
    with zipfile.ZipFile(output, "w") as archive:
        for name, blob in files:
            info = zipfile.ZipInfo(name, date_time=_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix, whatever built it
            info.external_attr = 0o100644 << 16
            archive.writestr(info, _git(root, "cat-file", "blob", blob), compresslevel=9)
    return [name for name, _ in files]


def release_notes(tag: str, changelog: str) -> str:
    """The body of the changelog section for a tag such as v0.28.0 or v0.28.0-beta.1."""
    version = tag.removeprefix("v")
    match = re.search(rf"^## {re.escape(version)}[ \t]*$\n(.*?)(?=^## |\Z)", changelog, re.MULTILINE | re.DOTALL)
    if not match or not (notes := match[1].strip()):
        raise ValueError(f"CHANGELOG.md has no section '## {version}' with text")
    return notes + "\n"


def release_plan(tag: str, releases: list[dict]) -> str:
    """What the release job has to do for a tag, given the repository's releases, drafts included.

    "create": there is none yet. "upload": there is a draft, so only make sure it has the ZIP. "keep": it is published
    and has the ZIP, so touch nothing. Anything else needs a human and raises.
    """
    found = [release for release in releases if release["tag_name"] == tag]
    if not found:
        return "create"
    if len(found) > 1:
        raise ValueError(f"{len(found)} releases exist for {tag}: delete all but one on GitHub, then run this again")
    if found[0]["draft"]:
        return "upload"
    if ZIP_NAME not in found[0]["assets"]:
        raise ValueError(
            f"the release {tag} is published without {ZIP_NAME}, so it can not be installed: attach it now"
        )
    return "keep"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    zip_parser = commands.add_parser("zip", help="build the release ZIP")
    zip_parser.add_argument("--ref", default="HEAD")
    zip_parser.add_argument("--output", type=Path, default=Path(ZIP_NAME))
    commands.add_parser("notes", help="print the release notes of a tag").add_argument("tag")
    plan_help = "print create, upload or keep; reads one release per line (tag_name, draft, assets) from stdin"
    commands.add_parser("plan", help=plan_help).add_argument("tag")
    args = parser.parse_args(argv)

    try:
        if args.command == "zip":
            names = build_zip(args.output, args.ref)
            print(f"{args.output}: {len(names)} files from {args.ref}")
        elif args.command == "plan":
            print(release_plan(args.tag, [json.loads(line) for line in sys.stdin if line.strip()]))
        else:
            sys.stdout.write(release_notes(args.tag, (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")))
    except ValueError as err:
        sys.exit(f"error: {err}")


if __name__ == "__main__":
    main()
