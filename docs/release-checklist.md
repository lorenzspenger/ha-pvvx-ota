# Release checklist

1. **Bump the version in three places**, all the same release: `custom_components/pvvx_ota/manifest.json` (`0.27.0b5` for a beta, `0.27.0` for a stable release), the `**Version X.**` line in `README.md` (`0.27.0-beta.5`, `0.27.0`) and a new top section `## 0.27.0-beta.5` or `## 0.27.0` in `CHANGELOG.md`. `tests/test_release_consistency.py` checks that the three agree.
2. **Run the checks locally**: `ruff check && ruff format --check`, `mypy`, `pytest -q --cov=custom_components/pvvx_ota --cov-branch --cov-report=json --cov-fail-under=95` and `python scripts/check_module_coverage.py 95`.
3. **Merge to `main` by pull request** and wait for the required checks (see the ruleset below) to pass.
4. **Tag the merge commit**, in the repository's tag style (manifest version, then tag): `0.27.0b5` is `v0.27.0-beta.5`, `0.27.0` is `v0.27.0`. Push the tag.
5. **Wait for the "Release check" workflow** (`.github/workflows/release-check.yml`). It runs lint, tests and validation on the tag and fails if the tag does not match the manifest version. Only when all of that is green, its last job builds `pvvx_ota.zip` from the tagged commit and creates a **draft** release with it: pre-release for a beta, with the version's changelog section as the notes. If the run fails, delete the tag, fix, and tag again. If you move a tag that already has a draft, delete the draft too, or it keeps its old notes.
6. **Publish the draft** on the Releases page, after checking that `pvvx_ota.zip` is listed under its assets and that the notes say what changed for users only. Users get a version only once it is published.

**Never publish a release without `pvvx_ota.zip`.** `hacs.json` has `zip_release`, so HACS and the Marketplace install exactly that file and fail without it. Do not write a release by hand on GitHub, and do not delete or replace the asset of a published release (its download count starts again at zero). If a release is out without the ZIP, attach it right away, from a current checkout of `main`: `python3 scripts/build_release.py zip --ref <tag>`, then `gh release upload <tag> pvvx_ota.zip`. Rerunning the workflow is safe: it completes a draft and leaves a published release alone.

## Releases from before the ZIP

Releases up to 0.28.0-beta.1 have no ZIP. Installed copies can be updated from them and put back on them, and so can new installs with Home Assistant's Marketplace. One case fails with HACS 2.0.5: once the newest stable release has a ZIP, downloading an older release without one into a Home Assistant that does not have the integration yet ends with "Could not download". Attaching a ZIP to those releases (the two commands above) avoids it.

## Download counts

GitHub counts downloads per release asset. To list them:

```bash
gh api --paginate repos/lorenzspenger/ha-pvvx-ota/releases --jq '.[] | "\(.tag_name) \([.assets[] | select(.name == "pvvx_ota.zip") | .download_count] | add // 0)"'
```

The numbers are downloads, not installations: every update, reinstall and switch back to a version counts again, and so does a download in a browser or by a mirror or bot. Not counted are releases without the ZIP, copies taken from the source code, and possibly downloads through a relay, which the Marketplace offers for users in China.

## When pvvx rebuilds a version

The "Rebuild check" workflow (weekly, or started by hand) fails when pvvx's images of the newest verified release differ from the pinned ones, and lists the boards. A board held on an earlier build (`HELD_BACK` in the generator) is only named, until pvvx builds its image for the right board again. A run that says it is incomplete, or that GitHub could not be reached, did not compare every image: run it again. Users with *Offer unverified firmware* off keep getting the pinned build in the meantime.

1. Find the commit that has pvvx's current images (`git log -1 -- 'bin/*_vNN.bin'` in a clone of `pvvx/ATC_MiThermometer`).
2. Compare the source with the pinned commit: the settings layout (`cfg_t`), the storage code and its version defines, the OTA code, the commands the integration sends and the connection handling. If the layout differs, the integration needs a code change first.
3. On a branch, set that commit in `RELEASES` of `scripts/generate_firmware_versions.py` and run `python scripts/generate_firmware_versions.py PATH_TO_CLONE`. Never edit `firmware_versions.py` by hand. Run the checks.
4. Test on a real sensor: flash the new build, then check the version, the settings and the encryption key after the flash and a settings write. Connect again some minutes later. Then flash back to the previous build without changing the battery.
5. Only then merge and release the new pin, with a changelog line that names the version and the date of the build. Sensors already on that version are not offered it; *Reflash firmware* flashes it.

## Proposed ruleset for `main` (the maintainer applies it; nothing here changes GitHub settings)

Settings, Rules, Rulesets, new branch ruleset, target `main`, enforcement active:

* Restrict deletions and block force pushes.
* Require a pull request before merging (0 required approvals is fine for a single maintainer).
* Require status checks to pass, branch up to date before merging, with exactly these status-check contexts (job ids; no job has a `name:`): `ruff`, `mypy`, `pytest`, `hassfest`, `hacs`. `hacs` is skipped on a private repository, and a skipped required check passes.
* Bypass list: the repository admin only, and use it rarely.

Optional second ruleset on tags `v*`: restrict updates only (so a tag cannot be moved); do not restrict deletions, or deleting a failed tag needs the admin bypass.
