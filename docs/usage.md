# Usage

Everything the integration offers and how it behaves. Back to the [README](../README.md).

## What it does

The integration updates and configures [pvvx ATC_MiThermometer](https://github.com/pvvx/ATC_MiThermometer) custom firmware over Home Assistant's own Bluetooth stack, through ESPHome Bluetooth proxies or a local adapter. Every sensor is one config entry. The sensor's readings stay with Home Assistant's BTHome integration; this integration only reads the firmware version and the configuration, writes settings and flashes firmware. It keeps no connection open and never polls the readings.

* One **update entity** per sensor: installed version read over Bluetooth, latest version from pvvx's [`firmware.json`](https://github.com/pvvx/ATC_MiThermometer/blob/master/firmware.json), install with progress, release notes, an optional beta and the choice of a specific version.
* **Settings entities** (intervals, TX power, display options, calibration offsets, clock sync, reboot), most of them disabled by default, with the settings saved before every flash.
* **Actions** to flash a version or a local file and to set the advert encryption and the PIN.
* **Repair issues** when something needs your attention, and a redacted diagnostics download.

## Requirements

* Home Assistant 2026.11.0 or newer.
* An ESPHome Bluetooth proxy with active connections (ESPHome 2026.10 or newer is recommended for fast flashes) or a local adapter that can connect. Keep the sensor close to the proxy: better than about -75 dBm.
* pvvx custom firmware already on the sensor. The first flash from stock firmware needs the [web flasher](https://pvvx.github.io/ATC_MiThermometer/TelinkMiFlasher.html).
* Firmware 4.2 to 5.9 gets the full settings ([version-layouts.md](version-layouts.md)); other versions get the update entity only. Boards: [supported-devices.md](supported-devices.md) and [display-layouts.md](display-layouts.md).

## Adding a sensor

*Settings → Devices & services → Add integration → pvvx Thermometer OTA*, or accept a discovered sensor. Discovery is only a hint and never connects: it matches the name `ATC_*`, service data 0x181A (pvvx custom format) and 0xFCD2 (BTHome v2). The manual picker lists every sensor in range that advertises one of these.

The confirm step connects once and reads the sensor's configuration block. If the sensor does not answer like a pvvx device the flow aborts; otherwise the board id and the firmware version are stored in the entry. Setting up an entry later (also at every Home Assistant start) makes no Bluetooth connection: it checks that a connectable scanner heard the sensor lately and creates the entities from the stored board and version.

The update and configuration entities are attached to the sensor's existing BTHome device (found by its Bluetooth address), so nothing on that device is renamed or moved. Without a BTHome device the integration creates a device of its own and moves the entities when a BTHome device appears.

A sensor with a **PIN** answers only over an encrypted link. It needs an ESPHome proxy with the pairing package, which pairs once and keeps the bond. The flow asks for the PIN, stores it in the entry (redacted in diagnostics, never logged) and pairs again by itself when the bond is lost. Details, the package and the limits: [pin-sensors.md](pin-sensors.md). A sensor with a PIN and no such proxy is ignored with a hint.

## Entities

All entities sit on the sensor's device, in the *Configuration* category (the update entity, the hardware version sensor and the clock drift sensor excepted). **Only three are enabled by default: the update entity and the *Restore settings from before the last flash or reset* and *Refresh configuration* buttons.** Everything else is registered but disabled: enable what you need under *Settings → Devices & services → pvvx Thermometer OTA → entities (show disabled)* → entity → *Settings → Enabled*. The default applies when an entity is first created; existing entities keep their state.

Which settings entities exist depends on the firmware version and board stored in the entry. Without a verified firmware (4.2 to 5.9) only the update entity, *Refresh configuration*, *Reflash firmware*, *Reboot sensor*, *Sync clock* and *Beta firmware* exist: no settings entities and no *Restore* or *Reset* buttons.

| Entity | Platform | Default | What it does |
|---|---|---|---|
| Firmware | update | on | Installed and latest version, install with progress, release notes, specific version |
| Restore settings from before the last flash or reset | button | on | Writes back the settings saved before the last flash or reset, and switches the encryption flag back on if it was on and the key is still on the sensor. Available only right after a flash or a reset to defaults, while the settings differ from the saved ones; once the settings matched, you restored them or you ignored the repair, it stays unavailable until the next flash or reset. Needs no other entity |
| Refresh configuration | button | on | Reads the configuration again (and sets the clock if automatic clock sync is on). The way to fill the settings after a failed read |
| Reflash firmware | button | off | Flashes the latest release (or the beta if the beta switch is on) even when the sensor is up to date, through the same path as *Install*. Unavailable while a flash runs |
| Reboot sensor | button | off | Sends the reboot command (`0x72`, reboot on disconnect); the sensor restarts in about 2 s and keeps its settings. Needs the sensor to confirm the command |
| Sync clock | button | off | Sets the sensor's clock to local time (`0x23`, the payload of TelinkMiFlasher's "Set Time") |
| Reset settings to defaults | button | off | Factory values for the configuration block, advertising type and encryption flag included. The settings before are saved first |
| Beta firmware | switch | off | Offer pvvx's beta instead of the stable release; kept in the entry options |
| Advertising interval | number | off | 0.0625 to 10 s in steps of 0.0625 s |
| Measure interval | number | off | A measurement every N advertising intervals, 2 to 25 |
| Temperature offset, Humidity offset | number | off | Calibration offsets, -12.5 to 12.5 in steps of 0.1 (°C and %). Firmware 4.8 or newer and a chip with known factory values. Relative to the chip's factory value; slope factors stay untouched and the sensor's reply is checked. Change only after comparing with a reference |
| TX power | select | off | A subset of the firmware's levels; a current value that is not listed shows as `raw_N` and is never changed. Levels above +3.01 dBm (+5.13, +7.79 and +10.46) feed the radio straight from the battery (VBAT mode); on a board that runs from a coin cell (LYWSD03MMC, MHO-C401, CGG1, MJWSD05MMC) a read with such a value raises the *TX power may be too high for the coin cell* issue, also when it was set with another tool. Choose +3.01 dBm or lower, or Ignore the issue if the sensor has an external supply. The options stay selectable and the issue clears once a read shows a lower level |
| Advertising type | select | off | See *Settings that can lock you out* |
| Long range PHY, BT5 PHY | switch | off | See *Settings that can lock you out* |
| Low power measurements | switch | off | pvvx's low-power measurement mode (`lp_measures`, on in the firmware defaults): on, the sensor chip measures in the background and its result is read at the next cycle, which saves current; off, the sensor wakes up to read the result right after the measurement (the SCD41 CO2 sensor measures every 30 s instead of every 5 s when on). SHTC3 boards always run with it off |
| Hardware version id | sensor | off | The hardware version byte of the configuration block (diagnostic, read only) |
| Clock drift | sensor | off | The drift in ppm of the last clock drift measurement (diagnostic, see *Clock drift calibration*) |

Display entities depend on the board (hardware id) and are all disabled by default:

| Boards | Entities |
|---|---|
| LYWSD03MMC family (0, 3, 4, 5, 10, 14) | Display temperature unit and Smiley (selects), Comfort smiley, Show battery on display and Screen off (switches) |
| MJWSD05MMC (9, 12) | Display temperature unit and Display content (selects), Comfort smiley, Two decimals on display, 12-hour clock, Show weekday and Screen off (switches); Date as DD/MM on the English variant (12) only |
| MHO-C401 (1, 8), CGG1 (2, 7), CGDK2 (6), MHO-C122 (11), MJWSD06MMC (13) | Display temperature unit and Screen off. On e-ink boards screen off freezes the last picture |
| Other boards (LYWSD02MMC, TS0201, ...) | no display entities, except Display temperature unit and Screen off on a board the integration does not know yet when the firmware reports a screen (firmware 4.7 or newer; they appear after the next reload or restart of the integration, once the sensor has been read) |

Older firmware lacks a few bits: *Screen off* needs 4.3 or newer, *Show weekday* 4.9 and *Date as DD/MM* 5.4. The meaning of each bit per board is in [display-layouts.md](display-layouts.md).

**Select option ids.** The state of every select is a stable lowercase id; Home Assistant shows the translated text (English and German). Use the id in automations; the ids do not change between releases.

| Select | Ids |
|---|---|
| Advertising type | `atc1441`, `pvvx`, `mi`, `bthome` |
| Display temperature unit | `celsius`, `fahrenheit` |
| Smiley | `off`, `happy`, `sad`, `ooo`, `frame_off`, `frame_happy`, `frame_sad`, `frame_ooo` |
| Display content | `time`, `temperature`, `humidity`, `battery_percent`, `battery_voltage` (the sensor can also report `external`, which cannot be selected) |
| TX power | `dbm_p10_46`, `dbm_p7_79`, `dbm_p5_13`, `dbm_p3_01`, `dbm_p0_04`, `dbm_m3_03`, `dbm_m9_89`, `dbm_m15_88`, `dbm_m25_18` (p = plus, m = minus, the digits are the dBm value), or `raw_N` for an unlisted current value |

**How the settings are read and written.** The first read runs in the background after setup: at once after a reload or a new entry, otherwise after Home Assistant has started, with the entries 4 s apart. It is skipped while no entity other than the update entity, *Restore settings from before the last flash or reset* and *Refresh configuration* is enabled. Until it succeeds the settings entities are *unavailable*. A failed read is retried after 5, 15 and 60 minutes; after that the next version read (see the options) or *Refresh configuration* fills them in. A sensor that refuses the link in that read (a PIN was set later, or the bond was lost) is not retried; a repair issue explains it. Nothing is polled afterwards.

A write reads the configuration block fresh inside its own connection, changes only the targeted bits and bytes, sends everything else back unchanged and compares the sensor's answer with what was requested (you get an error naming the stored value if the firmware clamped it). Changes arriving within 2 s share one connection. Nothing is written while a flash runs, and one lock makes sure that only one Bluetooth operation runs at a time across the whole integration. Not exposed: `adv_flags`, connect latency, averaging, the pseudo-random advertising delay and the history. The layout was compared with the firmware sources for 4.2 to 5.9 only, and writes are refused on any other version.

## Updating firmware

### Normal update

The update entity offers the latest release listed in pvvx's `firmware.json` for the sensor's own hardware id (the lookup pvvx's web flasher uses). Which file is flashed for that release is described under [Which build is flashed](#which-build-is-flashed). The list and the release notes are fetched at startup and every 12 hours over HTTPS without Bluetooth, are cached for 6 hours and never fetched more often than every 10 minutes.

The last good copy is also kept in Home Assistant's storage and used when GitHub cannot be reached: offers, the board check and `flash_file` work from it, a download of an image that is not cached still fails.

The installed version is read over Bluetooth (see the options). *Install* shows the progress.

The release notes dialog and `release_summary` are built from the version history table in pvvx's README for the versions between the installed and the offered one; if the README cannot be read you get a link. When the offered version is on the other side of 5.8 from the installed one, the release notes start with a note on what the flash erases, what is written back and what returns to its defaults.

Attributes of the update entity: `hardware_id`, `board`, `beta_version`, `beta_firmware_option`, `beta_status` (why a requested beta is not used), `last_error` (the last failed version read), `expected_proxy` and `expected_proxy_rssi` (the proxy and signal the next connection will probably use) and `queued_position`.

### Which build is flashed

pvvx rebuilds firmware under the same version number and file name, so a version number alone does not say what a sensor gets. The integration has checked one build of every verified release and knows it by its SHA-256.

* **Option *Offer unverified firmware* off (default):** *Install*, *Reflash firmware*, `flash_latest` and *Update all* flash the checked build, not the file pvvx publishes now. A board for which there is no checked build gets no update offer, and the update entity's `release_summary` says why.
* **Option on:** they flash pvvx's current build, also when the version number is a verified one.
* **Naming a version** (`version: "5.9"`) always gives the checked build, whichever way the option is set.

The release notes name the build that would be flashed with its date, and the log and the diagnostics say whether the image that was sent is the checked build.

A sensor reports only the version number, not the build. So a sensor already on 5.9 is not offered a rebuild of 5.9, and it cannot be told which build it runs. Press *Reflash firmware* to flash it again.

### Beta firmware

With the *Beta firmware* switch on and a beta in `firmware.json` (`betaver` plus a `betafw` list, often absent) that has an image for the sensor's hardware id, the update entity offers the beta (`latest_version` is `betaver`, the release summary says so). Otherwise it stays on stable and `beta_status` says why. A beta is offered only when it is newer than the stable release, so the switch never causes a downgrade. The beta image gets the same checks as a stable one (same board, within the BLE OTA size limit, Telink `KNLT` signature, header length); `betafw` entries must be on `raw.githubusercontent.com/pvvx/...` or `github.com/pvvx/...`.

### A specific version (also a downgrade)

The update entity accepts a version through the `update.install` action (the *Install* dialog of Home Assistant has no version field), for example in *Developer tools → Actions*:

```yaml
action: update.install
target:
  entity_id: update.thermometer_firmware
data:
  version: "5.7"
```

`pvvx_ota.flash_latest` takes the same `version`. Without a version the latest release is flashed, and naming a verified version always flashes its checked build ([Which build is flashed](#which-build-is-flashed)). Before anything is sent to the sensor:

* The version must be one of the verified releases, 4.2 to 5.9, with an image for the sensor's board, and that release must already know the sensor's hardware id (later boards need newer releases: the 2025 LYWSD03MMC, hardware id 14, needs 5.3). Anything else is refused with a message that lists the allowed versions. The installed version may be chosen again.
* The image is not taken by file name from pvvx's `master` (the names are reused for rebuilds). A table of release commits with the SHA-256 and size of every image (`firmware_versions.py`, generated by `scripts/generate_firmware_versions.py`) pins the bytes: the image is downloaded from that commit and the flash is refused if they differ. The board byte of the image header is checked where the table has one.
* Size, signature, battery check and queue work as for any flash.

A sensor that is deliberately kept on an older release keeps showing the newer one as an update (and is part of *Update all*). Press *Skip* in the update dialog (or call `update.skip`) to hide that release; the entity offers the next release again once pvvx publishes one. *Skip* changes nothing on the sensor.

A flash across firmware 5.7/5.8 in either direction is carried over as described under *After a flash*. After a downgrade below 4.7 read the settings again before writing them. Downgrades are derived from the firmware source and untested on hardware: read [known-limitations.md](known-limitations.md) first.

### Firmware newer than the integration knows

With the option *Offer unverified firmware* on and `firmware.json` offering a version above 5.9, the release summary and the release notes say that after the flash encryption and settings are not restored or checked and the settings entities are unavailable. The flash itself works as for any version.

### Stopping a running flash

There is no stop button. Reloading or disabling the sensor's entry (*Settings → Devices & services*) stops a transfer that has not yet sent the end marker: the sensor keeps its old firmware. Once the end marker is sent the sensor may already be applying the image, so the transfer is not cut and the version check after it decides the result. Restarting Home Assistant has the same effect as unloading.

### Battery check

Before a flash the integration reads the battery voltage from the voltage sensor of the sensor's BTHome device (no extra Bluetooth traffic) and refuses below the limit (default 2.5 V, an option) with a clear message. Only a voltage reported within the last 6 hours counts, the BTHome sensor is preferred if the device has several voltage sensors, and unavailable or unknown values are ignored. A battery percentage is not converted to volts. With no recent voltage known the flash goes ahead without a battery check: a warning is logged (with the age of the last report), the update entity shows the attribute `battery_check` while no voltage is known, and the last flash record (in the diagnostics) says `battery: unknown, not checked`. `flash_latest` and `flash_file` accept `force: true` to flash anyway; *Install* and *Reflash firmware* have no override, lower the limit in the options instead.

### Link quality

Before a flash the proxy it will probably use is looked up. If that proxy hears the sensor below -75 dBm a warning is logged and added to the error text should the flash fail; a flash is never refused for this. The transfer itself is judged on its first seconds: below 15 blocks per second (a normal link does 60 and more) the fast connection parameters are requested once more and the rate is measured again; if it is still that slow the flash is stopped before the end marker, the sensor keeps its old firmware and the failure names the rate, the proxy and the signal. More in [troubleshooting.md](troubleshooting.md).

### Queue and *Update all*

Firmware operations (*Install*, *Reflash firmware*, `flash_latest`, `flash_file`) run one at a time across all sensors. A second one is queued instead of refused: the update entity shows `in_progress` without a percentage and a `queued_position`, first come first served, for up to 2 hours. *Settings → Updates → Update all* therefore flashes the sensors one after another. Unloading an entry cancels its queued job.

### A local file

`pvvx_ota.flash_file` flashes a local `.bin`. The path must be allowed by `allowlist_external_dirs`, and the file must be at most 128 KiB (0x20000 bytes, checked before it is read) and named `<board>_v<NN>.bin` for the sensor's board (for example `MHO_C401_v59.bin`; `MHO_C401N_*` is refused for an `MHO_C401`). The board is derived from the firmware list (live or stored copy); without a list the action refuses. With `skip_board_check: true` only that check is skipped (no list is needed, so it also works offline): signature, size and header checks, the battery check, the slow-link stop and everything else still apply, and a WARNING is logged. A wrong image can stop a sensor from working. *Install*, *Reflash firmware* and *Update all* never skip the check.

## After a flash

Before every flash the integration saves the sensor's settings and whether BTHome encryption was on. From the end of the transfer until the version check below has ended, the update entity stays `in_progress` without a percentage and *Install* is refused, so a sensor that is rebooting cannot be flashed a second time. It is also shown after a Home Assistant restart while the resumed check waits and runs. The state ends when the check ends: success, the *flash may not have been applied* issue, a failure, or the entry being unloaded (the check then resumes at the next setup). After the transfer:

1. **Quiet period.** No other connection is opened to the sensor for 30 s (it is rebooting, which takes a few seconds), then the version check runs: up to 8 attempts, 30 s apart. The check is remembered in the entry data while it is outstanding. If Home Assistant restarts or the entry reloads in that window it runs again after the restart (a few seconds after setup at the earliest; dropped if the flash is more than 2 hours old). A carried key does not survive a restart, the calibration coefficients do, see step 3.
2. **Version check.** Once the new version is read, the failed-flash issues clear and the steps below run.
   * If the version read is not the expected one (for a downgrade: not exactly that version; otherwise below it), the *firmware update failed* issue says which version the sensor reports and nothing after it runs, because the image was not applied.
   * If the version cannot be read in 8 attempts the installed version stays unchanged and the *flash may not have been applied* issue is raised. A flash that ended with a stalled link after the end marker counts as unconfirmed and is decided by the same check.
   * Another flash of that sensor started by a service call is refused while this check is pending or running (about four minutes at most). After the *flash may not have been applied* issue a new flash is allowed: it keeps the settings saved before the first flash and, until Home Assistant restarts, the carried key, and its own check decides.
   * A flash waits (shown as in progress) while the sensor is still rebooting, at most 30 s. The first read after setup, the Refresh button and a settings write wait the same way (the settings and the Refresh call take that much longer; they are not refused); the quiet period after a flash, a reboot or a restart of the sensor is one and the same for all of them.
3. **Across firmware 5.7/5.8 (either direction)** the sensor erases everything it stored, encryption key included, and starts with defaults and a new random key. The integration therefore carries some things over.
   * **Before the flash** it reads the key (only if encryption is on) and keeps it in memory only. On a board with the time-adjust service it also reads the clock tick step, and on a board with a screen it reads the comfort parameters (command 0x20: the temperature and humidity range of the smiley, 8 bytes) if they differ from the defaults. It also reads the temperature/humidity calibration (the offsets) if the sensor runs firmware 4.8 or newer and they differ from the factory values; these 12 bytes are not secret and are kept in the entry data until they are written back or given up.
   * **Firmware 4.2-4.6** keeps its offsets in the configuration block instead, and they are not carried over to 4.7 or newer: the update dialog names them beforehand and, after the flash, a repair issue lists the old values (firmware 4.8 or newer can set them again with the offset numbers, which appear after the flash).
   * **After the version check** one connection does all of it, without any action from you: it writes the key back, switches encryption on (unless the option *Switch BTHome encryption back on after a flash* is off: the key is written either way, the option decides only about the flag), writes the calibration back (if the new firmware is 4.8 or newer; the sensor's reply is compared) and writes the saved settings back. Then the comfort parameters are written back (exactly the 8 bytes; the sensor's reply, which shows what it now holds, is compared) and the clock tick step is written back (if the board has the time-adjust service and the step differed from its default; the reply is compared, a difference is only logged as a warning and the next drift measurement corrects it) and the clock is set last. A comfort write that fails is repeated with the other missing parts (see below); one that the sensor answers with other values or without parameters is not repeated.
   * **If a part fails** the connection is repeated for what is still missing (up to three connections, 10 s and 30 s apart; the key stays in memory until the write is confirmed, and a write whose reply is lost is read back to see whether the sensor took it).
   * **Encryption outcomes:** if the sensor did not accept the key in any attempt, or Home Assistant restarted in the window, encryption stays off and the *the flash replaced the encryption key* issue explains the fix. If the sensor took the key and only the flag could not be switched on, the *encryption was not switched back on* issue is raised instead and `keep_key` fixes it.
   * **After a restart** the calibration is written back by the resumed check; if it cannot be written (or the check is dropped as too old) the *the calibration was not carried over the flash* issue is raised, which clears when you set an offset.
   * **Saved settings** include the whole configuration block, so connect latency, averaging, the LCD refresh, the advertising and measure intervals, TX power and the flags go back too (the advertising delay and the advertising count only when both firmware versions are 5.1 or newer; the hardware byte always stays the new firmware's). A snapshot taken by an older version falls back to the exposed settings only.
   * **Not carried over:** the trigger and reed-switch settings and the device name. They come back as the new firmware's defaults (pvvx's own note for 5.8 says a reconfiguration is required); set them again with TelinkMiFlasher.
   * **Comfort parameters:** carried on every flash across 5.7/5.8 in either direction (the command is the same in every version the integration verifies, 4.2 and newer; a board without a screen has none). If they cannot be written back, or Home Assistant restarted and the check was dropped as too old, the *the comfort parameters were not carried over the flash* issue names the lost limits and says to set them again with TelinkMiFlasher; it clears when you select *Ignore* or a later flash carries them. The *Restore settings* button does not cover them (it only writes the configuration block), and a flash that does not cross 5.8 leaves them alone.
   * **The PIN** is erased as well and is not carried over: on a PIN-bonded entry the *the flash erased the PIN* repair issue says so and stays until you set the PIN again with `pvvx_ota.set_pin` ([pin-sensors.md](pin-sensors.md)); the integration never sets a PIN itself.
4. **On the same side of 5.8** the BTHome encryption flag is switched back on if it was on before (the option above, default on) and the sensor still holds its key; the key itself is never read out, written or logged. Other settings are not re-applied automatically: if they differ from before the flash the *settings differ from before the flash* issue points at *Restore settings from before the last flash or reset*.
5. **Unverified newer firmware.** By default the update entity offers only the checked build of the newest release the integration has verified for the sensor's board, so *Update all* does not install firmware it has not checked (for example a future 6.0), except beta firmware while the *Beta firmware* switch is on. The sensor option *Offer unverified firmware* (off by default) offers pvvx's current build of its newest release instead; an explicit `version` in `update.install` or `pvvx_ota.flash_latest` is not affected, and a sensor that already runs something newer than the offered release is not downgraded by a request without a version. If the flash ended on a version the integration has not verified, no key, flag or setting is touched or checked and the *firmware not verified* issue is raised.

*Restore settings from before the last flash or reset* (and the repair flow of the reset issue) writes only the fields that differ, switches the encryption flag on without writing a key, and is never pressed automatically.

**When the saved settings stop counting.** The settings are saved before a flash or a reset to defaults and compared once, after the flash (and after the 5.7/5.8 carry-over) or after the reset. If they match, the saved copy is dropped at once. If they differ, the repair issue and the button stay until you restore them, or choose *Ignore* on the repair issue to keep the current settings. From then on nothing is compared any more: a setting you change later, with this integration, `set_encryption` or another tool, never makes the button available or brings the repair back. After a Home Assistant restart a saved copy that is already settled needs no read; one that is still waiting for its comparison behaves as before. The next flash or reset saves a new copy.

## Clock

The *Sync clock* button always sets the sensor's clock to local time. The integration also checks the clock in connections it makes anyway (the first read, the version read, *Refresh configuration*, the read before a flash, *Reboot sensor* and the last connection of the post-flash write-back) and sets it rarely, so there are no extra connections: on sensors that report when the clock was last set (all except the MJWSD05MMC and LYWSD02MMC) only if the sensor restarted or was never set, if it is more than 60 s off (a daylight saving switch, a large drift), or right after the drift calibration below changed the tick step; a clock a few seconds or tens of seconds off is left alone so that the drift measurement gets long windows.

On the other boards it is set if more than 5 s off.

Failures never affect the connection. The option *Set the clock automatically* switches the automatic part off. After a daylight saving change the display of the MJWSD05MMC and LYWSD02MMC can stay an hour off until their next connection; [examples.md](examples.md#set-the-clock-after-a-daylight-saving-change) has an automation that presses *Sync clock* on that day.

**Clock drift calibration.** A sensor's clock runs a little fast or slow. With *Set the clock automatically* on, the integration corrects this on firmware that has the time-adjust command (`0x24`; not the MJWSD05MMC and LYWSD02MMC, whose clock reply does not say when the clock was last set). It uses the same method as TelinkMiFlasher: the clock reply tells when the clock was last set (by the integration or any other tool) and to which local time, and the integration compares the sensor's count since then with the real time.

* **When it adjusts:** at least 24 hours have passed since the last set, the sensor's count differs from the real time by at least 10 s (below that the window simply keeps growing) and the resulting drift is at most 5000 ppm. It adjusts at most once per day and sensor and never retries a write that was not confirmed.
* **What it changes:** the sensor's tick step, within the range of the command (about plus/minus 2048 ppm). A sensor that drifts more than that is corrected as far as the step can go, with one INFO line saying so; the remaining drift stays and is not corrected further. The step is read back to check it, one INFO line is logged ("clock drift X ppm over N h, tick step A -> B") and the clock is set again as the start of the next measurement.
* **What is skipped:** a change of daylight saving time in the period makes the measurement implausible and it is skipped; a drift beyond 5000 ppm is not shown. A sensor restart resets the measurement (nothing is measured until the clock is set again); a Home Assistant restart does not matter, because nothing is remembered in Home Assistant.
* **Reset:** the tick step is stored in the sensor and is reset to its default by the *Reset settings to defaults* button. A flash across firmware 5.7/5.8 would reset it too, so the integration carries it over (see *After a flash*).

The diagnostic sensor *Clock drift* (disabled by default; enable it on the sensor's device page) shows the last measurement. Its state is the drift in ppm (positive: the sensor clock ran fast) with the time of the measurement, the window in hours, whether the tick step was changed and the current tick step delta from 16 000 000 (when known) as attributes. The last measurement is also part of the diagnostics file.

The *Clock drift* sensor is updated only by measurements made in connections that happen anyway, never causes a connection of its own (enabling it counts as an enabled settings entity, so the first read after a start runs for it), keeps its value over a restart of Home Assistant and stays unknown on a sensor that was restarted and has not been measured since. It is only created on boards that have the time-adjust service: it is not created on the MJWSD05MMC, the LYWSD02MMC and the MJWSD07MMC, and an entity that exists there is removed when the integration is next reloaded or Home Assistant restarts, after the first read has found out. How the integration finds out which boards qualify is in [design-notes.md](design-notes.md#clock-drift-details).

## Actions

All actions are admin only and target the sensor's update entity. Action names, fields and response keys are part of what stays stable from 1.0, see [stability.md](stability.md); `set_pin` is experimental.

| Action | Fields | What it does |
|---|---|---|
| `pvvx_ota.flash_latest` | `version` (optional, for example `"5.7"`), `force` (default false) | Flashes the latest release even if up to date, or the named one |
| `pvvx_ota.flash_file` | `path` (required), `force` (default false), `skip_board_check` (default false) | Flashes a local file, see *A local file* |
| `pvvx_ota.set_encryption` | `enable` (required), `key` (optional, 32 hex characters), `keep_key` (default false) | See below |
| `pvvx_ota.set_pin` | `pin` (0 to 999999, 0 = off), `confirm` (must be true) | See below |

**`set_encryption`.** With `enable` it stores a key and switches encrypted adverts on: a key you give, or a generated one when encryption is currently off.

When encryption is already on, `enable: true` with neither `key` nor `keep_key` is refused and changes nothing (a new key would cut the sensor off from BTHome): pass `keep_key: true` to keep the key BTHome already has, or an explicit `key`; with `enable: false` it switches them off.

The **key is returned only in the action's response** (Developer tools → Actions shows it) and is never put in an entity, attribute or log. Home Assistant's BTHome entry for the sensor then needs that key; this integration does not touch it.

With `keep_key: true` (and no `key`) only the flag is switched on and the key the sensor still holds stays as it is (nothing is returned); it fails if the sensor holds no key and is refused while the *the flash replaced the encryption key* issue is open.

A change raises the *advert encryption changed* issue. If the sensor does not confirm a key write, the key is read back (read only): when it holds the key you gave (or the generated one) the call succeeds, otherwise it fails with a message saying whether nothing changed, the sensor holds another key, or the key is unknown; in the last two cases call it again with your BTHome key. When BTHome no longer matches the key on the sensor it opens its own *enter the key* dialog in Home Assistant: that is where a generated key goes. The `note` in the response is English only (the response is data, not a translated text).

**`set_pin`.** Refuses unless `confirm: true`. A PIN needs the proxy bond described in [pin-sensors.md](pin-sensors.md); setting or changing the PIN erases the sensor's bonds. On a PIN-bonded entry the new PIN is stored and the sensor is paired again through its proxy; clearing the PIN (0) removes the bond from the entry and the proxy. On an entry without a bond the *PIN was set* issue appears until you *Reconfigure* the entry. The PIN is write only: never read back or logged, and stored only in the entry of a bonded sensor.

Values passed to actions can be visible in Home Assistant's event bus and in automation traces: call these two actions from Developer tools, and do not enable debug logging for `bluetooth`, `habluetooth` or `bleak_esphome` while setting a key or PIN.

## Settings that can lock you out

These can make a sensor disappear from Home Assistant or lock out this integration. Every one is opt-in: the entities are disabled by default and the actions are admin only.

| What | How | Consequence |
|---|---|---|
| Advertising type | Select, disabled | Anything but BTHome stops Home Assistant's BTHome integration from receiving the sensor. The *advertising type is not BTHome* issue stays until a read shows BTHome again |
| Long range PHY, BT5 PHY | Switches, disabled | ESP32 proxies may not receive coded-PHY or BT5 adverts: the sensor can vanish until it is power cycled (long range resets on power-off) |
| Encryption and bindkey | `pvvx_ota.set_encryption` | See *Actions* |
| PIN | `pvvx_ota.set_pin` | See *Actions* |
| Reset settings to defaults | Button, disabled | Resets advertising type and the encryption flag too, so the BTHome link may break. The settings before are saved and *Restore settings from before the last flash or reset* offers them again (the encryption flag too, if it was on and the key is still there). The *settings were reset to defaults* issue offers the same restore with *Submit* |

## Options

*Settings → Devices & services → pvvx Thermometer OTA →* the sensor *→ Configure*:

| Option | Default | Meaning |
|---|---|---|
| Minimum battery voltage for a flash | 2.5 V (range 1.8 to 3.2, step 0.05) | A flash is refused below this voltage unless `force` is set |
| Set the clock automatically | on | Check and set the clock in connections made anyway |
| Switch BTHome encryption back on after a flash | on | Whether the encryption flag is switched back on after a flash. Across 5.7/5.8 the old key is written back either way |
| How often to read the sensor's version | every 3 days | Every day, every 3 days, every 7 days or never. Never means only on demand (*Refresh configuration*, `homeassistant.update_entity`), after a flash and in the first read after a start while a settings entity is enabled. The firmware list and the update offers are refreshed separately every 12 hours without Bluetooth, so offers do not depend on this. Applies as soon as you save it |

The *Beta firmware* switch is also an entry option; it keeps its value while the switch entity is disabled.

## Repair issues

Each issue belongs to one sensor and survives a restart.

| Issue | Appears when | Clears when |
|---|---|---|
| Firmware update failed (`flash_failed`) | A flash ended with an error, including a failed connection before anything was sent; the old firmware keeps running. The text is translated for a timeout, a lost or too slow link and a stalled end (the technical detail is in the log) | After the next successful flash, or when a version read shows the latest firmware. Also raised when the check after a flash reads another version than the expected one |
| Flash may not have been applied (`flash_unconfirmed`) | The image was sent but the new version could not be read in 8 attempts | The next successful read of the sensor, also after a Home Assistant restart: the expected version or a newer one clears it (a flash to an older version needs exactly that version) and the encryption and settings work after the flash runs once; another version replaces it with the *firmware update failed* issue |
| Firmware not verified (`firmware_unverified`) | A flash ended on a version above 5.9 or otherwise not verified | A read shows a verified version |
| The flash replaced the encryption key (`encryption_key_replaced`) | A flash across 5.7/5.8 could not carry the key over | `set_encryption` with `enable` has switched encryption on (with your old key, or a new one that you enter in the BTHome entry); `keep_key` is refused meanwhile |
| Encryption was not switched back on (`encryption_restore_failed`) | The flag could not be set again after a flash or a restore (also when the key was carried over and only the flag failed) | A read shows encryption on, however it was switched on |
| The calibration was not carried over the flash (`calibration_not_carried`) | The coefficients kept for a flash across 5.7/5.8 could not be written back (also after a restart that outlasted the check) | You set a temperature or humidity offset, or a later flash across the boundary carries the calibration |
| The calibration offsets were not carried over the flash (same issue, other text) | A flash from firmware 4.2-4.6, which keeps the temperature/humidity offsets in the configuration block, to 4.7 or newer; the repair names the old values | You set an offset (firmware 4.8 or newer) or select *Ignore* |
| The comfort parameters were not carried over the flash (`comfort_not_carried`) | The comfort range kept for a flash across 5.7/5.8 could not be written back (the sensor kept other values, did not answer, or Home Assistant restarted in the window); the repair names the old limits | You select *Ignore*, or a later flash across the boundary carries the comfort parameters; set them again with TelinkMiFlasher |
| Advert encryption changed (`encryption_changed`) | `set_encryption` changed the state | Home Assistant receives a reading from the sensor through BTHome again; if it stays, the BTHome entry's bindkey does not match |
| Advertising type is not BTHome (`adv_type_changed`) | A write set another advertising type | A read shows BTHome |
| The flash erased the PIN (`pin_erased_after_flash`) | A flash across 5.7/5.8 on a PIN-bonded entry | `pvvx_ota.set_pin` has run (with 0 if you no longer want a PIN); *Ignore* if you do not need a PIN. Without a proxy that can pair the sensor, add the pairing package first ([pin-sensors.md](pin-sensors.md)) |
| Settings differ from before the flash (`settings_differ_after_flash`) | After a flash the settings differ from the saved ones | The settings match again (*Restore settings from before the last flash or reset*), or you choose *Ignore* to keep the current settings |
| Settings were reset to defaults (`reset_defaults`) | *Reset settings to defaults* changed the sensor | *Submit* in the issue (or the restore button) brings the saved settings back, or a read shows them; to keep the current settings close the dialog and choose *Ignore* in the issue's menu |
| A PIN was set (`pin_set`) | The sensor refuses the link on an entry without a bond | *Reconfigure* pairs it, or the sensor can be read without a PIN again |
| Pairing lost (`pin_bond_lost`) | A bonded sensor refuses even after pairing again with the stored PIN, or the pairing after `set_pin` failed | The next successful read. Fix it with *Reconfigure* (enter the PIN again) or the pair button of a hand-made proxy setup |
| Paired proxy not available (`pin_proxy_missing`) | Three reads in a row failed because the proxy that holds the bond no longer sees the sensor (removed, renamed, replaced or offline) | The next successful read, or a successful *Reconfigure*, which pairs through another proxy |

While a sensor is being added, a failed pairing leaves a *could not be paired with its PIN* notice (`pin_pairing_failed`) that disappears once the sensor has been added. Deleting an entry removes all its issues. Fix steps for the PIN issues: [pin-sensors.md](pin-sensors.md) and [troubleshooting.md](troubleshooting.md).

## Diagnostics

*Download diagnostics* on a sensor's entry gives the entry data and options, the service list the sensor reported (as a number and by name), the decoded configuration block (it holds no key), the capabilities, the firmware list summary (`live` or `stored`, when fetched, age), the last clock read, the last clock drift measurement, the timings and result of the last flash, the proxy the last connection used, the saved settings snapshot, the devices and the entity ids. Keys, PINs and passkeys are redacted, Bluetooth addresses keep only their last three bytes (`XX:XX:XX:0A:CF:E5`) and user-chosen names are replaced: proxies are `proxy_1`, `proxy_2`, ... the same way everywhere in one file. The layout of the file is not a stable interface and can change in any version; do not build automations or tools on it.

## Timeouts and limits

The values you are most likely to meet:

* A connection attempt gives up after 25 s.
* A whole flash is cancelled after 90 minutes; a queued flash waits up to 2 hours.
* The image may be at most 128 KiB; larger images need the web flasher.
* A flash on a link below 15 blocks per second is stopped before the end marker (see *Link quality*).
* After a flash or a reboot no other connection is opened for 30 s, and the version check then makes 8 attempts, 30 s apart.
* The firmware list is refreshed every 12 hours without Bluetooth.

The full table of timeouts and limits is in [design-notes.md](design-notes.md#timeouts-and-limits).

## Removal

* **One sensor:** *Settings → Devices & services → pvvx Thermometer OTA →* the sensor's entry *→ ⋮ → Delete*. The integration's entities and issues for that sensor disappear. Nothing is changed on the sensor, and the BTHome entry, device, name, area and entities are never touched. A sensor that was ignored because of a PIN is removed the same way (*Ignored* section, *Delete*) and is then offered again.
* **The integration:** delete every entry, remove automations that use the `pvvx_ota.*` actions, then (HACS) *Remove*, or delete `custom_components/pvvx_ota` by hand, and restart Home Assistant.

## Languages

The interface is available in English and German. Select values are stable ids (see above), so automations keep working in either language.

See also [examples.md](examples.md), [data-updates.md](data-updates.md), [known-limitations.md](known-limitations.md) and [design-notes.md](design-notes.md).
