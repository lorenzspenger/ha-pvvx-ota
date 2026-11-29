# Changelog

## Unreleased

- **A flash that fails early no longer loses what it took over from an unconfirmed flash.** If a second flash over a *flash may not have been applied* one stops before the end marker (download, connection, transfer), the encryption key and the calibration it carries stay, the earlier flash stays unconfirmed, and the next successful read still writes them back. After a Home Assistant restart a flash over an unconfirmed one keeps the saved calibration and carries it on.
- **A flash that fails before the end marker leaves your settings snapshot as it was** (a snapshot still waiting for Restore stays; without one the new snapshot is settled), so *Restore settings from before the last flash or reset* is not offered for settings you change later. A flash that did not change the firmware settles its snapshot too.
- **The key and calibration write-back after a flash waits while another sensor is being flashed** instead of using up its attempts.
- **The check of the pairing package version on a proxy starts also when the proxy connects after Home Assistant has started** or its version sensor is added later.
- **A flash cannot start while the work after a settled flash is still running** (key, calibration and settings write-back).
- **Waiting for a rebooting sensor before a flash no longer blocks the other sensors.** The clock offset and the drift measurement use the same moment.
- **The repair *the calibration was not carried over the flash* shows the lost offsets and can write them back** (*Fix*). They are kept until written, set by hand or ignored.
- **Translated flash errors also when the signal is weak;** the signal strength stays in the log. A failed download or firmware list, a version that does not match after the flash and a flash stopped by unloading have their own texts (English and German).
- **The restore button is not left available when the only difference is the encryption flag that *Switch BTHome encryption back on after a flash* leaves off.**

- **Texts: the *settings were reset to defaults* dialog says where *Ignore* is, the *the flash erased the PIN* repair covers "no PIN wanted" and "no pairing proxy", the option *Switch BTHome encryption back on after a flash* is described correctly, and the German texts use "du" throughout.** The docs list the PIN repair and the enabled-by-default *Refresh configuration* button.
- **The post-flash work across firmware 5.7/5.8 uses one connection** after the version read, instead of up to four: key, encryption flag, calibration and settings are written in it and the clock is set last. What a connection could not finish is retried (up to three connections).
- **The encryption key carried over a flash across 5.7/5.8 is written back also when *Switch BTHome encryption back on after a flash* is off;** the option now decides only about the encryption flag. The option's description says so (English and German).
- **The calibration carried over a flash across 5.7/5.8 survives a Home Assistant restart in the window** and is written back after it. If it cannot be written, the new repair issue *the calibration was not carried over the flash* is raised instead of an INFO line in the log.
- **The first read after setup, the Refresh button and settings writes wait (at most 30 s) while the sensor is rebooting,** like a flash does, instead of connecting to it. There is one quiet period per sensor.
- **A flash that fails before the end marker no longer leaves the key marker in the saved settings.**
- **Docs: the settings that are not carried over a flash across 5.7/5.8** (connect latency, averaging, LCD refresh, advertising delay, comfort parameters, trigger and reed-switch settings, device name, clock tick step) and that pvvx itself says a reconfiguration is needed after 5.8.
- **The encryption key carried over a flash across firmware 5.7/5.8 is written back up to three times** (10 s and 30 s apart) instead of once, and is kept until the write is confirmed. If the sensor took the key and only the encryption flag could not be switched on, the *encryption was not switched back on* repair is raised (not *the flash replaced the encryption key*), so the flag-only fix stays available.
- **A key write that gets no reply is read back,** after the carried-key write-back and in `pvvx_ota.set_encryption`. If the sensor holds the intended key the call succeeds (a generated key is returned as usual); otherwise the error says whether nothing changed, another key is on the sensor, or the key is unknown. Keys are never logged or put in an error.
- **A flash across firmware 5.7/5.8 on a PIN-bonded sensor raises the repair issue *the flash erased the PIN*,** which asks you to set the PIN again with `pvvx_ota.set_pin` and clears once that has run. The integration still never sets a PIN itself.
- **The *encryption was not switched back on* and *the flash replaced the encryption key* repairs name `keep_key` and BTHome's own *enter the key* dialog** (English and German). The docs say that the `note` of the `set_encryption` response is English only.
- **The diagnostics dump also lists the last clock sync, the state of the flash session and the ids of the open repair issues of the sensor.**
- **Resetting to factory settings keeps the saved settings of a flash that has not been compared or restored yet** instead of replacing them.
- **New diagnostic sensor *Clock drift* (German: *Uhrabweichung*), disabled by default:** the drift in ppm of the last clock drift measurement, with the time, the window in hours, whether the tick step was changed and the tick step delta as attributes. It keeps its value over a restart, causes no connection of its own and stays unknown on sensors without the time-adjust command.
- **The *Reconfigure* dialog is called *Pair with PIN*** (German: *Mit PIN koppeln*) and its text covers storing a PIN, pairing for the first time and moving the pairing to another proxy.
- ***Reconfigure* on a sensor that has no PIN stops with "This sensor has no PIN; nothing to do here"** (German: *Dieser Sensor hat keine PIN; hier ist nichts zu tun.*) instead of asking for a PIN or reporting a missing pairing proxy. A sensor with an open *PIN was set* issue is paired as before.
- **Docs: an example automation that sets the clock of the MJWSD05MMC and LYWSD02MMC after a daylight saving change.**
- **The saved settings are compared once, right after a flash or a reset to defaults, and then dropped.** If they match, or once you have restored them or chosen *Ignore* on the repair, the restore button stays unavailable and the *settings differ from before the flash* and *settings were reset to defaults* repairs do not come back until the next flash or reset. Settings you change on purpose later, also with `set_encryption` or another tool, are no longer offered for undoing.
- **After a Home Assistant restart the restore button is no longer available for a sensor whose saved settings were already dropped,** without waiting for a read.
- **The restore button is called *Restore settings from before the last flash or reset*** (German: *Einstellungen von vor dem letzten Flash oder Reset wiederherstellen*). The two repair texts mention *Ignore*.
- **Updating keeps things as they are:** saved settings of earlier versions are dropped unless a settings repair for the sensor is open.
- **A flash that cannot connect to the sensor now raises the *firmware update failed* repair issue too,** with a text of its own. A refused request (battery too low, version not available) still raises none.
- **Failed flashes are translated (English and German),** in the error and in the repair issue, for a timeout, a lost link, a too slow link and a flash that ended without a clear result. Other failures keep the sensor's English text after the translated sentence; the technical detail stays in the log.
- **A flash started without a known battery voltage says so:** the update entity shows `battery_check` while no recent voltage is known and the last flash record says the check was not done. The flash is not blocked.
- **A timeout while the end marker is written, or a flash that times out after it, counts as "may have been applied":** the version is read back and the carried key and the saved settings are kept, instead of the flash being treated as failed.
- **`update.install` or `flash_latest` with the version that is currently offered no longer needs a pinned image** and works for a release that the table of verified releases does not list yet.
- **Docs: how to stop a running flash, and *Skip* for a sensor that stays on an older release.**
- **`pvvx_ota.set_pin` refuses a PIN on a sensor without a bond while no proxy that hears it offers the pairing action (`pair_pvvx`),** and changes nothing on the sensor. Install the pairing package on a proxy in range first (see `docs/pin-sensors.md`). Clearing the PIN (0) and PIN-bonded sensors are unchanged.
- **PIN pairing gives up on a sensor that is not reached after about 35 s instead of 52 s or more, and the integration now waits long enough for it to end,** so the one retry works and Home Assistant no longer connects while the proxy still holds the link. **Recompile your proxies with the pairing package (now version 3);** until then the *pairing package out of date* repair issue shows.
- **The *pairing package out of date* repair issue clears by itself** when the proxy reports the current version, not only at the next pairing.
- **The *could not be paired with its PIN* repair issue is removed** when the sensor is added without a PIN and when its entry is deleted.
- **Docs: `pvvx_clear_pin` says to delete an existing entry first and where to read its result.**
- **A tick-step write of the clock drift calibration whose read-back fails is treated as a possible change:** the clock is set again as the new baseline, instead of the old offset being applied twice.
- **Changes still waiting in a batch when a sensor is unloaded or removed are dropped** instead of being written to a removed entry or leaving a repair issue behind.
- **A device-registry change (a BTHome device added or removed) no longer reloads a sensor while it is being flashed or its post-flash check is pending;** the reload follows when both have ended.
- **After a flash the update entity stays "in progress" until the version check has finished,** and *Install* is refused meanwhile. This also applies to a check resumed after a Home Assistant restart.
- **A flash started by a service call is refused while the version check after the previous flash is pending or running.** A retry after "flash not confirmed" no longer loses the carried encryption key, the calibration or the saved settings. A flash over a result that stayed unconfirmed is allowed and keeps the settings saved before the first flash (and the carried key until Home Assistant restarts). A flash waits, shown as in progress, while the sensor is still rebooting.
- **After a flash the version check compares the version with the one flashed.** If the sensor reports another one, the *firmware update failed* issue names it and the encryption and settings work after the flash is skipped.
- **A flash that could not be confirmed is settled by the next successful read of the sensor,** also after a Home Assistant restart (the *Refresh configuration* button, a poll or the setup read): the *Flash may not have been applied* issue clears for the expected version and the encryption flag and the settings check run once; for another version it turns into the *firmware update failed* issue. Before, this stayed open for a reflash of the same version, a release below the latest and a downgrade, and the work after the flash never ran. The *Flash may not have been applied* repair text says so.
- **The clock sync sets the sensor to the time at the moment of the write,** not the time of the read.
- **The clock drift calibration measures the time since the last set in UTC,** so a daylight saving change or a changed time zone no longer counts as drift.
- **Several settings of one sensor changed by one scene or service call now share one connection,** also when they are of the same kind (for example two switches), instead of one connection each.
- **The diagnostics now also hide the sensor title and the proxy name in the error texts of the last flash** (weak-signal notice, pairing and silent-link errors).
- **`pvvx_ota.set_encryption` with `enable: true` and neither `key` nor `keep_key` is refused when encryption is already on,** and changes nothing on the sensor. Use `keep_key: true` or give a `key`. With encryption off, a new key is still generated and returned.
- **Text fixes.** The *Set the clock automatically* option now describes the 60 s rule and the drift calibration; the `set_pin` texts say the PIN is stored in the entry for a sensor paired through a proxy and that TelinkMiFlasher is not the only way to remove it; the *Flash may not have been applied* repair names the *Refresh configuration* button and no longer says to enable it first; the docs no longer claim the *Install* dialog has a version field.
- **The *Refresh configuration* button is enabled by default** and does not cause the read after a start by itself. Existing installs keep the state the entity registry has; enable it on the device page if it is still disabled.
- **The pairing package's *pvvx package version* sensor is published by the sensor itself**, so a proxy with its own `esphome: on_boot` reports it too.

## 0.27.0-beta.1

Git tag `v0.27.0-beta.1`, manifest version `0.27.0b1`.

- **The automatic clock sync sets the clock much less often on sensors that report when it was last set:** only after a restart, when it is more than 60 s off, or after the tick step was corrected. Other sensors keep the 5 s rule.
- **Automatic clock drift calibration.** On sensors with the time-adjust command, the integration measures how far the clock drifted since its clock was last set (at least 24 hours, at least 5 s, the same method as TelinkMiFlasher) and corrects the sensor's clock tick step, at most once a day. It follows the option *Set the clock automatically*; the last measurement is in the diagnostics.
- **A flash across firmware 5.7/5.8 now also carries over the temperature and humidity calibration (the offsets)** when both firmware versions are 4.8 or newer and the offsets are not the factory values. They were reset by the flash before. After a Home Assistant restart in the window they are still lost.
- **`flash_file` refuses a file above 128 KiB before reading it** with a translated error, instead of loading the whole file first.
- **The battery check only uses a voltage reported within the last 6 hours,** prefers the BTHome voltage sensor if the device has several, and ignores unavailable or unknown values. Without a recent voltage it logs a warning with the age of the last report and flashes anyway; a battery percentage is not converted to volts.
- **Timeouts, lost links, too-slow links and "not a pvvx sensor" now show a fully translated error message** (English and German) instead of a translated prefix with the English reason.
- **The slow-link abort text now fits sensors without a PIN too.** It says to move a proxy closer to the sensor, and for a PIN sensor to pair it through a closer proxy with *Reconfigure*.
- **A silent probe on a PIN-bonded link no longer starts a new pairing.** The sensor is paired again only after an authentication or encryption error, or after two silent probes in a row.
- **New repair issue *paired proxy not available* (`pin_proxy_missing`).** It appears after three failed reads in a row because the proxy that holds the bond no longer sees the sensor, points at *Reconfigure*, and clears on the next successful read or a successful reconfigure.
- **Adding a sensor while a flash or *Update all* runs shows the error "a firmware operation is running" instead of waiting.**
- **Unloading, reloading or removing a sensor while its firmware is being sent stops the transfer before the end marker,** so the sensor keeps its old firmware. After the end marker the transfer finishes and the version check runs at the next setup.
- **While one sensor is flashed, the settings entities, *Restore previous settings* and the buttons of the other sensors show their state correctly** instead of staying stale. Configuration writes are still refused for all sensors during a flash.
- **The *flash may not have been applied* issue clears on any successful read at or above the expected version,** also when the version did not change. A flash to an older version clears it only when that exact version is read.

## 0.26.0

Git tag `v0.26.0`, manifest version `0.26.0`. Same code as 0.26.0-beta.6; contains everything from the 0.25.0 and 0.26.0 betas. Summary since 0.24.0:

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

## 0.26.0-beta.6

Git tag `v0.26.0-beta.6`, manifest version `0.26.0b6`.

- **Breaking: `pvvx_ota.flash_latest` no longer has the `status_every` field**; the status is read after every 8th block.
- **New page `docs/stability.md`, "What stays stable from 1.0":** it lists the stable, experimental and not stable interfaces.
- **`pvvx_ota.set_pin` is marked experimental** in its action name and in the documentation. The diagnostics layout is documented as not stable.
- **Repair issue ids are listed as not stable** in `docs/stability.md`.
- **The `confirm` field of `pvvx_ota.set_pin` is no longer marked required** in the action dialog; the action still refuses unless it is true.
- **Removing the last entry also removes the *pairing package out of date* repair issues.**

## 0.26.0-beta.5

Git tag `v0.26.0-beta.5`, manifest version `0.26.0b5`.

- **The pairing package has a watchdog and a `pvvx_clear_pin` action:** a pairing run that hangs is stopped after 90 s (result `timeout`) and the pairer is free again; the integration retries once, like *no connection*. `pvvx_clear_pin(mac, pin)` is an experimental rescue for a sensor whose pairing is broken, documented in `docs/pin-sensors.md`.
- **The pairing package reports a version** (*pvvx package version* diagnostic sensor). An older or missing version logs one warning per proxy and raises the *pairing package out of date* repair issue, which clears when a later pairing finds the current version.
- **The proxy's pairing entities are found by the name the package gives them**, so renaming them in Home Assistant no longer breaks pairing.
- **The package install snippet shows both `@main` and a release tag** (`@v<release>`).
- **The *firmware not verified* repair issue has its text** (English and German).
- **The PIN pairing steps say "30 to 40 seconds"** instead of "about 25 seconds".
- **The `flash_latest` action description** says what it does: flash the latest release or the named `version`, with `status_every` and `force`.
- **`docs/usage.md` rewritten from the current code.** Corrections in the troubleshooting, PIN sensor, known limitations, supported functions, data update and design notes pages.

## 0.26.0-beta.4

Git tag `v0.26.0-beta.4`, manifest version `0.26.0b4`.

- **Diagnostics hide Bluetooth addresses and user-chosen names:** addresses keep only their last three bytes (`XX:XX:XX:0A:CF:E5`), proxies are `proxy_N`, devices `device_N`, the entry title `sensor` and entity ids `<domain>.<key>`; PINs and keys stay redacted.

## 0.26.0-beta.3

Git tag `v0.26.0-beta.3`, manifest version `0.26.0b3`.

- **The clock read-back after a set and its "clock did not keep the set time" warning are removed.**
- **After a flash the clock is set last**, after the key and settings are written back.

## 0.26.0-beta.2

Git tag `v0.26.0-beta.2`, manifest version `0.26.0b2`.

- **Clock diagnostics:** every clock read is logged at debug level with the sensor's time, its last-set time and the offset; the "clock set" line shows when the sensor was last set and whether it restarted since; diagnostics include the last clock read.

## 0.26.0-beta.1

Git tag `v0.26.0-beta.1`, manifest version `0.26.0b1`.

- **Install a specific firmware version, including an older one:** `update.install` accepts `version` (for example `5.7`), `pvvx_ota.flash_latest` has a new `version` field.
- **Only verified releases 4.2 to 5.9 with an image for the sensor's board are accepted**, and not older than the firmware that knows the sensor's hardware id; a refusal lists the allowed versions.
- **Older images come from pinned pvvx commits** and are checked against a SHA-256 and size table before the flash; from 4.7 on the board byte in the image header is checked too.
- **New script `scripts/generate_firmware_versions.py`** regenerates that table from a clone of pvvx/ATC_MiThermometer.
- **A downgrade across firmware 5.7/5.8 carries over settings and encryption key**, as an update does.
- **An unconfirmed flash counts as done only if the sensor reports exactly the version that was flashed.**
- **New docs:** `docs/downgrade-research.md` (source research behind this).
- **Firmware newer than this integration knows (for example the pvvx 6.0 beta) is marked in the release notes**, and after such a flash the new *firmware not verified* repair issue says that encryption and settings were not restored or checked; it clears once the sensor runs a verified version.
- **Reconfigure pairs a sensor whose PIN was set after it was added:** the *PIN was set* repair issue now leads to *Reconfigure*, which stores the PIN and pairs through a proxy that offers `pair_pvvx`; without such a proxy it stops with a hint. The entry, its options and settings stay.
- **`pvvx_ota.set_pin` keeps the entry in step with the sensor:** on a PIN-bonded entry the new PIN is stored and the sensor is paired again through its proxy (the *pairing lost* issue appears if that fails); clearing the PIN removes the bond from the entry and asks the proxy to forget it. The response of a bonded entry carries `paired`.
- **The post-flash version check survives a restart or reload:** a restart, entry reload or integration update within a few minutes after a flash now runs the check afterwards (encryption restored, differing settings flagged, installed version updated; a flash across firmware 5.7/5.8 raises the *encryption key replaced* issue).

## 0.26.0-dev.1

Git tag `v0.26.0-dev.1`, manifest version `0.26.0.dev1`. Test build from the `feat/specific-version` branch; not for general use.

- **Install a specific firmware version, including an older one:** `update.install` accepts `version` (for example `5.7`), `pvvx_ota.flash_latest` has a new `version` field.
- **Only verified releases 4.2 to 5.9 with an image for the sensor's board are accepted**, and not older than the firmware that knows the sensor's hardware id; a refusal lists the allowed versions.
- **Older images come from pinned pvvx commits** and are checked against a SHA-256 and size table before the flash; from 4.7 on the board byte in the image header is checked too.
- **New script `scripts/generate_firmware_versions.py`** regenerates that table from a clone of pvvx/ATC_MiThermometer.
- **A downgrade across firmware 5.7/5.8 carries over settings and encryption key**, as an update does.
- **An unconfirmed flash counts as done only if the sensor reports exactly the version that was flashed.**
- **New docs:** `docs/downgrade-research.md` (source research behind this).

## 0.25.0-beta.7

Git tag `v0.25.0-beta.7`, manifest version `0.25.0b7`.

- **Breaking for automations that use the old select option text:** the five select entities now use stable option ids and show translated texts. Advertising type: `ATC1441`, `pvvx custom`, `Mi`, `BTHome` -> `atc1441`, `pvvx`, `mi`, `bthome`. Temperature unit: `°C`, `°F` -> `celsius`, `fahrenheit`. Smiley: `frame off` ... `frame ooo` -> `frame_off`, `frame_happy`, `frame_sad`, `frame_ooo` (`off`, `happy`, `sad`, `ooo` unchanged). Display content: `battery %`, `battery V` -> `battery_percent`, `battery_voltage` (others unchanged). TX power: `+3.01 dBm` -> `dbm_p3_01`, `-3.03 dBm` -> `dbm_m3_03` (same pattern for every level). An unlisted value: `raw N` -> `raw_N`.

## 0.25.0-beta.6

Git tag `v0.25.0-beta.6`, manifest version `0.25.0b6`.

- **The sensor's clock is also set in the periodic version read** and in the check after a flash.
- **A failed or unconfirmed flash is logged as a warning** by the integration.

## 0.25.0-beta.5

Git tag `v0.25.0-beta.5`, manifest version `0.25.0b5`.

- **A flash across firmware 5.7/5.8 (either direction) keeps encryption working**: the key is carried over in memory and written back after the version check.
- **The saved settings are written back automatically after such a flash.**
- **New repair issue "the flash replaced the encryption key"** when the key could not be carried over; `set_encryption` with the old key (or a new one) clears it.
- **`keep_key` is refused while that issue is open.**
- **Firmware 5.6 is now verified** and gets the full settings.
- **"Advert encryption changed" no longer clears on a signal strength or diagnostic reading** of the BTHome entry.

## 0.25.0-beta.4

Git tag `v0.25.0-beta.4`, manifest version `0.25.0b4`.

- **`pvvx_ota.set_encryption` has a new `keep_key` option** that switches encryption on with the key the sensor still holds, without needing to know it.

## 0.25.0-beta.3

Git tag `v0.25.0-beta.3`, manifest version `0.25.0b3`.

- **Repair issues now stay after a Home Assistant restart.**

## 0.25.0-beta.2

Git tag `v0.25.0-beta.2`, manifest version `0.25.0b2`.

- **"Advert encryption changed" is a repair issue again**; it clears when Home Assistant receives the next reading from the sensor through BTHome.
- **"Settings were reset to defaults" is a repair issue again**; its dialog restores the previous settings, and the issue clears once the sensor's settings match the saved ones again (after restoring here or with the *Restore previous settings* button, or after a fix with another tool).
- **`set_encryption` raises the "advert encryption changed" issue only when the encryption flag or the key actually changes.**
- **"Restore previous settings" also switches the encryption flag back on** when it was on and the sensor still holds its key; otherwise the "encryption was not switched back on" issue is raised.
- **Restore previous settings and the repair dialog also bring encryption back** when a reset changed only the encryption flag.
- **"Advert encryption changed" also clears when the BTHome entry is added again** after the issue was raised.
- **"Settings were reset to defaults" is not raised when the sensor already had default settings.**
- **The "encryption was not switched back on" text also covers a restore after a reset.**

## 0.25.0-beta.1

Git tag `v0.25.0-beta.1`, manifest version `0.25.0b1`.

- **"Advert encryption changed" and "settings were reset to defaults" are notifications instead of repair issues**; existing ones are removed.
- **Switching encryption on with `set_encryption` clears the "encryption was not switched back on" repair issue.**
- **Repair issues clear themselves once a read shows the cause is gone**, also when it was fixed with another tool: advertising type not BTHome, encryption not switched back on, a PIN that was set, settings that differ after a flash.
- **The "firmware update failed" and "flash may not have been applied" issues also clear when a version read shows the latest firmware.**

## 0.24.0

Git tag `v0.24.0`, manifest version `0.24.0`. Contains everything from 0.24.0-beta.1 and beta.2, plus:

- **Clearer "could not connect" message when adding a sensor**: it no longer rules out a PIN and suggests removing the PIN if it keeps failing.

## 0.24.0-beta.2

Git tag `v0.24.0-beta.2`, manifest version `0.24.0b2`.

- **Icons for every entity and action**, shown in the entity list and the action picker.
- **Device classes**: the Reflash button is shown as an update button and the advertising interval as a duration.
- **A device created by the integration shows the installed firmware version** (when no BTHome device exists).
- **New documentation pages**: use cases, supported devices, supported functions, how data is updated, known limitations and examples (linked from the README).
- **Quality scale file lists every rule up to Platinum**, each marked done or exempt.

## 0.24.0-beta.1

Git tag `v0.24.0-beta.1`, manifest version `0.24.0b1`.

- **The firmware list is stored**: the last good list and release notes are kept across restarts and used while GitHub cannot be reached (update offers, board check, `flash_file`).
- **Diagnostics show where the firmware list comes from** (live or stored, fetch time, age); the log says once when the stored copy is in use.
- **`flash_file` has a new option `skip_board_check`** (off by default) that skips only the board check; every other check still applies and each use is logged as a warning.
- **`flash_file` without a firmware list is refused** with an error that names `skip_board_check`.

## 0.23.0

First stable release. Git tag `v0.23.0`, manifest version `0.23.0`.

- **Faster post-flash check**: no connection to the sensor for 30 s after a flash, then the new version is read after 30 s and retried every 30 s (8 attempts).
- **A normal reboot after a flash is no longer reported as "unverified"**.
- **Reflash button text**: a flash takes about 1.5 to 3 minutes on a good link.

## 0.23.0-beta.6

Git tag `v0.23.0-beta.6`, manifest version `0.23.0b6`.

- **A newer flash replaces the waiting post-flash version check**; unloading cancels it.
- **Internal cleanup**: no behaviour change, tests and CI dependencies pinned.

## 0.23.0-beta.5

Git tag `v0.23.0-beta.5`, manifest version `0.23.0b5`.

- **Translated error messages** (English and German).
- **Invalid input is reported as such**: a bad key or PIN, a file path that is not allowed or unreadable, a low battery without `force` and a missing `confirm`.
- **A PIN-bonded sensor is refused** when the proxy its connection runs through cannot be verified; nothing is sent to it.
- **Internal cleanup**: strict typing, shared state in its own module, reproducible CI.

## 0.23.0-beta.4

Git tag `v0.23.0-beta.4`, manifest version `0.23.0b4`.

- **A stalled link after the end marker is not counted as a successful flash**: the flash ends as unverified, the failure issue stays and the version is read back.
- **New repair issue "flash may not have been applied"** when the version cannot be read back after a flash.
- **Fewer database writes**: the proxy path, signal strength, queue position and last error of the update entity are no longer recorded.
- **Unavailable sensors are logged once** when they become unreachable and once when they are back.
- **Error and repair texts** no longer say that PIN sensors are unsupported.

## 0.23.0-beta.3

Git tag `v0.23.0-beta.3`, manifest version `0.23.0b3`.

- **Link loss during a flash** is reported as a failed flash with the "flash failed" repair issue.
- **A setting changed while another change is being written** is no longer dropped.
- **A lost PIN bond** during a poll, refresh or the post-flash check is handled like at setup (log line, repair issue or re-pairing).
- **Adding a PIN sensor by hand** that cannot be paired no longer puts it on the ignored list (new abort message).
- **Removing a PIN sensor asks its proxy to forget the bond** (needs the updated ESPHome package with the new `forget_pvvx` action; older packages keep the bond).
- **Documentation**: the PIN is stored in the config entry (redacted in diagnostics) and passes through Home Assistant's event bus; the integration does not compute the image CRC, the sensor verifies it.

## 0.23.0-beta.2

Git tag `v0.23.0-beta.2`, manifest version `0.23.0b2`.

- **Quieter logs**: connection, encryption, pairing and flash timing details moved from INFO to DEBUG.
- **Shorter README**; details moved to `docs/`.
- **PIN-protected sensors are marked experimental**.

## 0.23.0-beta.1 (first public beta)

Git tag `v0.23.0-beta.1`, manifest version `0.23.0b1`. Install it as a pre-release (see the README).

- **Firmware update entity** per sensor: installed version read over Bluetooth, latest from pvvx's `firmware.json`, install with progress, release notes, optional beta firmware.
- **Flashing over any Bluetooth path** Home Assistant has (ESPHome proxies or local adapters): the image is chosen for the sensor's hardware id and checked before sending (board, size, signature), one operation at a time, queue for *Update all*.
- **Safer flashes**: fast connection parameters requested through the proxy, a slow-link check that stops the flash before the end marker, a weak-signal warning, a battery check.
- **Sensor settings** (verified firmware 4.2 to 5.9): advertising and measure interval, TX power, display options per board, calibration offsets, clock sync, reboot, refresh; settings are saved before a flash and can be restored afterwards. Most entities are disabled by default.
- **Opt-in dangerous settings**: BTHome encryption and bindkey (`set_encryption`), PIN (`set_pin`), advertising type, PHY, reset to defaults.
- **PIN-protected sensors** through an ESPHome proxy with the `esphome/pvvx_pin_pairing.yaml` package: the config flow asks for the PIN and pairs through the proxy; the bond is repaired automatically when the stored PIN is known.
- **Repair issues** for failed flashes, lost pairing, encryption not restored and settings that differ after a flash.
- **Diagnostics download**, English and German translations.
