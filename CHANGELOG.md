# Changelog

## Unreleased

- Home Assistant 2026.11 or newer is now required.
- **You get the firmware build that was checked.** With *Offer unverified firmware* off, *Install*, *Reflash firmware*, `flash_latest` and *Update all* now flash the checked build; with it on, pvvx's current one. Naming a version gives the checked build.
- **The update dialog names the build** and its date; the log and the diagnostics say whether the flashed image was the checked one.
- **No checked build yet for `TH03ZBPS`, `MC7CH` and `ZB2TH01SHTC3`:** these boards get an update offer only with *Offer unverified firmware* on, and `release_summary` says why.
- **A sensor already on 5.9 is not offered a rebuild of 5.9**; *Reflash firmware* flashes it again.
- **Releases come with `pvvx_ota.zip`**, which HACS and the Marketplace now install; it can also be used for a manual install. The `main` branch can no longer be installed through them.

## 0.28.0-beta.1

- **A sensor at the edge of range is no longer reported as "not pvvx firmware":** when adding a sensor, no answer or a dropped link shows a retryable error (*Could not reach the sensor*) instead of aborting; actions on an existing sensor say the sensor did not answer.
- **Calibration offsets of firmware 4.2-4.6** that are lost by an update are now named in the update dialog and in a repair issue.
- **Firmware that is newer than the integration has verified is no longer offered by default**, so *Update all* does not install it. The new sensor option *Offer unverified firmware* offers it.
- **Repairs:** the *TX power too high for a coin cell* repair issue is now removed together with the sensor.
- **Install steps for Home Assistant 2026.11+** (Marketplace) in the README.
- **Every firmware image is checked against the sensor's board** before flashing, including the latest, beta and local-file images.
- **Closing the PIN dialog after a pairing** makes the proxy forget the bond it created.
- **More reliable after errors:** a failing flash cleanup no longer blocks settings until a restart, a failed reset keeps *Restore*, and an unexpected error after a flash that carried an encryption key raises the *key replaced* repair issue.
- **Clearer texts:** field descriptions in the setup dialog, a masked key field in `set_encryption`, and a hint to restart the proxy when several flashes through it fail.
- **New docs:** *Getting started* and a glossary.
- **Flashes across firmware 5.8 also keep the comfort limits** (the smiley's temperature and humidity range); if they cannot be written back, a repair issue lists them.
- **Shutting down Home Assistant during a flash** no longer delays the shutdown: a transfer is stopped before the end and the sensor keeps its old firmware; a flash that was already sent is checked after the next start.
- **An install shows as in progress right away** (while it connects, downloads and reads the current settings), not only once the transfer begins.

## 0.27.0

Same code as 0.27.0-beta.5. Summary since 0.26.0:

- **Recompile your proxies with the pairing package (now version 3).**
- **Flashes across firmware 5.7/5.8** keep the encryption key, calibration, clock drift correction and settings; only comfort, trigger, reed-switch settings and the device name are reset.
- **Safer flashing:** the version is checked after every flash, and a retry keeps key, calibration and settings.
- **Automatic clock drift calibration** with a new *Clock drift* sensor (disabled by default).
- **PIN sensors:** *Pair with PIN* replaces *Reconfigure* and works with Home Assistant 2026.12.
- **New:** *Low power measurements* switch and repair issues for an unavailable paired proxy, too-high TX power on coin cells, an erased PIN and a lost calibration.
- **Smaller fixes** to Restore, the battery check, `set_encryption`, unknown display boards, texts and diagnostics.

## 0.26.0

Same code as 0.26.0-beta.6; contains everything from the 0.25.0 and 0.26.0 betas. Summary since 0.24.0:

- **Breaking: select options are stable ids** (for example `bthome`, `fahrenheit`, `dbm_p3_01`) with translated texts; automations that use the old option text need the id.
- **Breaking: `pvvx_ota.flash_latest` no longer has the `status_every` field**; the status is read after every 8th block.
- **Install a specific firmware version, including an older one:** `update.install` and `pvvx_ota.flash_latest` accept `version`; only verified releases with an image for the sensor's board are accepted, downloaded from pinned pvvx commits and checked against a SHA-256 table.
- **A flash across firmware 5.7/5.8 (either direction) keeps encryption and settings:** the key is carried over in memory and written back with the saved settings; if that is not possible the *flash replaced the encryption key* repair issue says so.
- **Firmware 5.6 is verified.** Firmware newer than the integration knows (for example the pvvx 6.0 beta) is marked in the release notes, and after such a flash the *firmware not verified* repair issue appears.
- **Repair issues clear themselves** once the cause is gone, stay after a Home Assistant restart, and *settings were reset to defaults* offers *Restore* in its dialog. *Restore previous settings* also switches encryption back on when the key is still on the sensor.
- **`pvvx_ota.set_encryption`** raises its repair issue only on a real change and has a `keep_key` option to switch encryption on with the key the sensor still holds.
- **The post-flash version check survives a restart or reload.**
- **PIN sensors:** *Reconfigure* pairs a sensor whose PIN was set later; `set_pin` keeps the stored PIN and the proxy pairing in step; `set_pin` is marked experimental. The pairing package has a watchdog, a `pvvx_clear_pin` rescue action and a version sensor; its entities are found by their package names.
- **Clock:** set in the periodic version read and last after a flash; the log line says when the sensor was last set and whether it restarted.
- **A failed or unconfirmed flash is logged as a warning.**
- **Diagnostics hide Bluetooth addresses and user-chosen names.**
- **Documentation:** `docs/usage.md` rewritten from the code; new pages `docs/stability.md` and `docs/downgrade-research.md`.

## Earlier versions and betas

The beta releases of 0.27.0 and 0.26.0 and all versions before 0.26.0 are in the [changelog archive](docs/changelog-archive.md).
