"""The release ZIP: what HACS and the Marketplace extract into custom_components/pvvx_ota, and when the release job acts."""

import importlib.util
import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

import custom_components.pvvx_ota  # noqa: F401  (the autouse fixtures patch it, also when this file runs alone)

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("build_release", ROOT / "scripts/build_release.py")
build_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_release)

SOURCE = "custom_components/pvvx_ota"


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


def _write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with a committed integration and some things that must not reach the ZIP."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, f"{SOURCE}/manifest.json", '{"version": "1.0.0"}')
    _write(repo, f"{SOURCE}/__init__.py", "committed = True\n")
    _write(repo, f"{SOURCE}/translations/en.json", "{}")
    _write(repo, "tests/test_something.py", "")
    _write(repo, "README.md", "")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    _write(repo, f"{SOURCE}/__pycache__/__init__.cpython-314.pyc", "cache")
    _write(repo, f"{SOURCE}/untracked.py", "")
    _write(repo, f"{SOURCE}/__init__.py", "committed = False\n")
    return repo


def _build(repo: Path, output: Path) -> zipfile.ZipFile:
    build_release.build_zip(output, "HEAD", repo)
    return zipfile.ZipFile(io.BytesIO(output.read_bytes()))


def test_zip_holds_the_committed_integration_at_its_top_level(repo: Path, tmp_path: Path):
    with _build(repo, tmp_path / "a.zip") as archive:
        assert archive.namelist() == ["__init__.py", "manifest.json", "translations/en.json"]
        assert archive.read("__init__.py") == b"committed = True\n"  # not the edited working tree


def test_same_commit_gives_the_same_bytes(repo: Path, tmp_path: Path):
    _build(repo, tmp_path / "a.zip").close()
    copy = tmp_path / "clone"
    shutil.copytree(repo, copy)
    for path in (copy / SOURCE).rglob("*"):
        if path.is_file():
            path.touch()
            path.chmod(0o600)
    _build(copy, tmp_path / "b.zip").close()
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()


def test_a_commit_without_the_integration_is_refused(repo: Path, tmp_path: Path):
    _git(repo, "rm", "-rqf", SOURCE)
    _git(repo, "commit", "-qm", "two")
    with pytest.raises(ValueError, match="manifest.json"):
        build_release.build_zip(tmp_path / "a.zip", "HEAD", repo)


def test_a_symlink_is_refused(repo: Path, tmp_path: Path):
    (repo / SOURCE / "link.py").symlink_to("__init__.py")
    _git(repo, "add", f"{SOURCE}/link.py")
    _git(repo, "commit", "-qm", "two")
    with pytest.raises(ValueError, match="not a regular file"):
        build_release.build_zip(tmp_path / "a.zip", "HEAD", repo)


def test_hacs_json_names_the_zip_the_script_builds():
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert hacs["zip_release"] is True
    assert hacs["filename"] == build_release.ZIP_NAME
    workflow = (ROOT / ".github/workflows/release-check.yml").read_text()
    assert f"--output {build_release.ZIP_NAME}" in workflow


def test_notes_are_the_tags_changelog_section():
    changelog = (
        "# Changelog\n\n## Unreleased\n\n- later\n\n## 1.1.0-beta.1\n\n- **New:** beta.\n\n## 1.0.0\n\n- first\n"
    )
    assert build_release.release_notes("v1.1.0-beta.1", changelog) == "- **New:** beta.\n"
    assert build_release.release_notes("v1.0.0", changelog) == "- first\n"
    with pytest.raises(ValueError, match="1.1.0"):
        build_release.release_notes("v1.1.0", changelog)


def _release(tag: str = "v1.0.0", *, draft: bool, assets: list[str]) -> dict:
    return {"tag_name": tag, "draft": draft, "assets": assets}


@pytest.mark.parametrize(
    ("releases", "plan"),
    [
        ([], "create"),
        ([_release("v0.9.0", draft=False, assets=[])], "create"),
        ([_release(draft=True, assets=[])], "upload"),
        ([_release(draft=True, assets=["pvvx_ota.zip"])], "upload"),
        ([_release(draft=False, assets=["pvvx_ota.zip"])], "keep"),
    ],
)
def test_release_plan(releases: list[dict], plan: str):
    assert build_release.release_plan("v1.0.0", releases) == plan


@pytest.mark.parametrize(
    ("releases", "message"),
    [
        ([_release(draft=False, assets=[])], "published without pvvx_ota.zip"),
        ([_release(draft=True, assets=[])] * 2, "2 releases exist"),
    ],
)
def test_release_plan_leaves_the_rest_to_a_human(releases: list[dict], message: str):
    with pytest.raises(ValueError, match=message):
        build_release.release_plan("v1.0.0", releases)


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
    build_release.main(["zip", "--output", str(tmp_path / "pvvx_ota.zip")])
    assert "from HEAD" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_release(draft=True, assets=[])) + "\n\n"))
    build_release.main(["plan", "v1.0.0"])
    assert capsys.readouterr().out == "upload\n"
    with pytest.raises(SystemExit, match="no section"):
        build_release.main(["notes", "v0.0.0"])
