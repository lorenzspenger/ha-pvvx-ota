# Getting started

A short path from nothing to your first firmware update. Back to the [README](../README.md). Unfamiliar words are explained in the [glossary](glossary.md).

## Before you start

* Home Assistant **2026.11.0** or newer, with the BTHome integration receiving your sensor (the pvvx firmware advertises in the BTHome format by default).
* An **ESPHome Bluetooth proxy** with active connections (ESPHome 2026.10 or newer is recommended for fast flashes), or a local Bluetooth adapter that can connect. Keep the sensor close to the proxy: better than about -75 dBm.
* **pvvx custom firmware already on the sensor.** A sensor with stock Xiaomi firmware needs its first flash with the pvvx [web flasher](https://pvvx.github.io/ATC_MiThermometer/TelinkMiFlasher.html); after that this integration can update it. Firmware 4.2 to 5.9 gets the full settings, other versions only the update entity ([supported devices](supported-devices.md)).
* A sensor **without a PIN**. PIN sensors are experimental, see [PIN-protected sensors](pin-sensors.md).

## Install

Follow the [Install section of the README](../README.md#install) (Marketplace or manual).

## Add the sensor

1. *Settings → Devices & services → Add integration → pvvx Thermometer OTA*, or accept the discovered sensor (it advertises as `ATC_xxxxxx`).
2. Pick the sensor if you added it by hand. The integration connects once to read the sensor's configuration. If it does not answer, move the sensor closer to a proxy and try again.

## What you see afterwards

* The entities sit on the sensor's existing BTHome device; nothing on that device is renamed or moved.
* Only three entities are enabled by default: the update entity and the buttons *Refresh configuration* and *Restore settings from before the last flash or reset*. All settings entities (intervals, TX power, display options, offsets, clock sync and more) are disabled; enable the ones you need on the device page.
* The update entity shows the installed version (read over Bluetooth, by default every 3 days) and the latest release from pvvx. The sensor options (*Configure*) have a minimum battery voltage for a flash (default 2.5 V), automatic clock setting (on) and switching BTHome encryption back on after a flash (on). Beta firmware is offered only while the *Beta firmware* switch (a disabled entity) is on, and pvvx's current builds, including firmware the integration has not verified, only with the sensor option *Offer unverified firmware* ([which build is flashed](usage.md#which-build-is-flashed)).

The full list is in [usage.md](usage.md#entities) and [usage.md](usage.md#options).

## Your first update

Open the update entity and press *Install* (or use *Settings → Updates*). A flash takes about 1.5 to 3 minutes on a good link and shows its progress. Before it starts, the integration checks the image for your board and the battery voltage, and saves the sensor's settings. If anything looks wrong (weak link, low battery), it stops and the sensor keeps its old firmware.

After the transfer the sensor restarts. The integration waits about 30 s and then checks the new version; the update entity stays in progress until that check ends. If settings differ afterwards, a repair issue offers to restore them. Details: [After a flash](usage.md#after-a-flash).

**Battery cost.** A flash keeps the sensor connected for a few minutes, which uses more battery than normal operation. The documentation has no measured figure; the integration refuses a flash below the minimum battery voltage (default 2.5 V) so a nearly empty battery does not end a flash halfway. Try one sensor first.

## If something goes wrong

See [troubleshooting](troubleshooting.md). A failed flash normally leaves the old firmware running.
