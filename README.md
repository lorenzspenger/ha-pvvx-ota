# pvvx Thermometer OTA

Home Assistant custom integration that updates and configures [pvvx ATC_MiThermometer](https://github.com/pvvx/ATC_MiThermometer) custom firmware over Home Assistant's own Bluetooth stack, so it works through ESPHome Bluetooth proxies without extra setup. **Version 0.28.0-beta.1.**

> **Supported: pvvx sensors without a PIN.** Sensors with a PIN only work through an *experimental, not stable* workaround (an ESPHome package) that can fail on some sensors. For reliable use, remove the PIN with TelinkMiFlasher. See [PIN-protected sensors](docs/pin-sensors.md).

> **Risk notice.** Flashing over Bluetooth can fail (weak link, empty battery, bugs). The integration checks the image, refuses a low battery and stops a too-slow flash before the final step, so the old firmware normally keeps running, but a flash uses battery and an update may reset settings. **Use at your own risk, without warranty.** Try one sensor first and keep the [web flasher](https://pvvx.github.io/ATC_MiThermometer/TelinkMiFlasher.html) at hand.

> **New here?** Read [Getting started](docs/getting-started.md) for the short path from install to first update. Unfamiliar words: [glossary](docs/glossary.md).

## What you get

* An **update entity** per sensor: installed version read over Bluetooth, latest from pvvx's `firmware.json`, install with progress, release notes, optional beta firmware. *Update all* flashes your sensors one after another.
* **Safety checks**: image checked for the sensor's own board, battery check, settings saved before a flash (restore button afterwards), slow-link abort before the end marker, repair issues for failed flashes.
* **Sensor settings** as entities (intervals, TX power, display options, calibration offsets, clock sync, reboot). Most are disabled by default; enable what you need.
* **Actions**: `pvvx_ota.flash_latest`, `pvvx_ota.flash_file` (local `.bin`), `pvvx_ota.set_encryption`, `pvvx_ota.set_pin` (experimental, admin only).
* PIN-protected sensors: experimental workaround only, see [docs/pin-sensors.md](docs/pin-sensors.md).
* Diagnostics download, English and German UI.

## Requirements

* Home Assistant **2026.10.0** or newer.
* ESPHome Bluetooth proxies with **active connections** (ESPHome 2026.10+ recommended for fast flashes), or a local adapter that can connect. Keep the sensor close to its proxy (better than about -75 dBm).
* pvvx custom firmware **already on the sensor** (the first flash from stock firmware needs the web flasher).
* Firmware 4.2 to 5.9 get the full settings; other versions only the update entity. Boards: see [usage](docs/usage.md).

## Install

Home Assistant **2026.11 or newer** (HACS is built in as the *Marketplace*):

1. *Settings → Marketplace* → *Add from link* (top right), enter `lorenzspenger/ha-pvvx-ota` (or the full GitHub URL), choose type *Integration* if asked, *Add*. The first time, the Marketplace asks you to connect GitHub.
2. Open the repository in the list, *Install*, confirm the version. Then add the integration (see Setup); restart Home Assistant if a repair says so.

Home Assistant **2026.10** with HACS installed: HACS → three-dot menu → *Custom repositories* → add `https://github.com/lorenzspenger/ha-pvvx-ota`, type *Integration*; open the repository in HACS, *Download*, restart Home Assistant.

Manual: download `pvvx_ota.zip` from the [release](https://github.com/lorenzspenger/ha-pvvx-ota/releases), unpack it into a folder `<config>/custom_components/pvvx_ota/` (the files are at the top level of the ZIP) and restart. For a release without the ZIP, copy `custom_components/pvvx_ota` from its source code instead.

## Setup

*Settings → Devices & services → Add integration → pvvx Thermometer OTA*, or accept a discovered sensor (it advertises as `ATC_xxxxxx`). The entry confirms with one Bluetooth connection. The update entity appears on the sensor's existing BTHome device.

## Stability

Which entities, actions, options and package contracts stay stable from 1.0 is listed in [docs/stability.md](docs/stability.md).

## Known issues

* PIN sensors are experimental: a sensor can refuse even after a correct pairing ([details and fix](docs/pin-sensors.md)).
* A slow or weak link aborts the flash on purpose; the old firmware keeps running. Move the proxy closer and retry.
* An update can switch off BTHome encryption or reset settings; the integration restores what it can and raises repair issues.

## Documentation

* [Getting started](docs/getting-started.md) and [glossary](docs/glossary.md)
* [Use cases](docs/use-cases.md), [supported devices](docs/supported-devices.md), [supported functions](docs/supported-functions.md)
* [Usage](docs/usage.md): entities, options, actions and flashing details
* [Examples](docs/examples.md): automations
* [How data is updated](docs/data-updates.md), [known limitations](docs/known-limitations.md)
* [Troubleshooting](docs/troubleshooting.md): diagnostics, logs, slow links, common problems
* [PIN-protected sensors](docs/pin-sensors.md)
* [Design notes](docs/design-notes.md), [display layouts](docs/display-layouts.md), [firmware versions](docs/version-layouts.md)

Bug reports: [issues](https://github.com/lorenzspenger/ha-pvvx-ota/issues) (please attach the diagnostics download; it has Bluetooth addresses, user-chosen names, PINs and keys redacted).

## License

[MIT](LICENSE)
