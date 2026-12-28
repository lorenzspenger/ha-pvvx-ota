# Release checklist

1. **Bump the version in three places**, all the same release: `custom_components/pvvx_ota/manifest.json` (`0.27.0b5` for a beta, `0.27.0` for a stable release), the `**Version X.**` line in `README.md` (`0.27.0-beta.5`, `0.27.0`) and a new top section `## 0.27.0-beta.5` or `## 0.27.0` in `CHANGELOG.md`. `tests/test_release_consistency.py` checks that the three agree.
2. **Run the checks locally**: `ruff check && ruff format --check`, `mypy`, `pytest -q --cov=custom_components/pvvx_ota --cov-branch --cov-report=json --cov-fail-under=95` and `python scripts/check_module_coverage.py 95`.
3. **Merge to `main` by pull request** and wait for the required checks (see the ruleset below) to pass.
4. **Tag the merge commit**, in the repository's tag style (manifest version, then tag): `0.27.0b5` is `v0.27.0-beta.5`, `0.27.0` is `v0.27.0`. Push the tag.
5. **Wait for the "Release check" workflow** (`.github/workflows/release-check.yml`). It runs lint, tests and validation on the tag and fails if the tag does not match the manifest version. A tag push cannot be blocked, so the gate is a rule: do not publish the GitHub release until this run is green (users only get a version once it is published). If it fails, delete the tag, fix, and tag again.
6. **Publish the release** on GitHub from that tag (pre-release for a beta), with the changelog section as the notes: what changed for users only.

## When pvvx rebuilds a version

The "Rebuild check" workflow (weekly, or started by hand) fails when pvvx's images of the newest verified release differ from the pinned ones, and lists the boards. A run that says it is incomplete, or that GitHub could not be reached, did not compare every image: run it again. Users with *Offer unverified firmware* off keep getting the pinned build in the meantime.

1. Find the commit that has pvvx's current images (`git log -1 -- 'bin/*_vNN.bin'` in a clone of `pvvx/ATC_MiThermometer`).
2. Compare the source with the pinned commit: the settings layout (`cfg_t`), the storage code and its version defines, the OTA code, the commands the integration sends and the connection handling. If the layout differs, the integration needs a code change first.
3. On a branch, set that commit in `RELEASES` of `scripts/generate_firmware_versions.py` and run `python scripts/generate_firmware_versions.py PATH_TO_CLONE`. Never edit `firmware_versions.py` by hand. Run the checks.
4. Test on a real sensor: flash the new build, then check the version, the settings and the encryption key after the flash and a settings write. With clock setting on, make at least three more connections without rebooting the sensor, and keep one connection open for longer than 5 minutes. Then flash back to the previous build without changing the battery.
5. Only then merge and release the new pin, with a changelog line that names the version and the date of the build. Sensors already on that version are not offered it; *Reflash firmware* flashes it.

## Proposed ruleset for `main` (the maintainer applies it; nothing here changes GitHub settings)

Settings, Rules, Rulesets, new branch ruleset, target `main`, enforcement active:

* Restrict deletions and block force pushes.
* Require a pull request before merging (0 required approvals is fine for a single maintainer).
* Require status checks to pass, branch up to date before merging, with exactly these status-check contexts (job ids; no job has a `name:`): `ruff`, `mypy`, `pytest`, `hassfest`, `hacs`. `hacs` is skipped on a private repository, and a skipped required check passes.
* Bypass list: the repository admin only, and use it rarely.

Optional second ruleset on tags `v*`: restrict updates only (so a tag cannot be moved); do not restrict deletions, or step 5 needs the admin bypass.
