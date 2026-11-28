# Troubleshooting

Back to the [README](../README.md).

## Reporting problems

Open an [issue](https://github.com/lorenzspenger/ha-pvvx-ota/issues) and attach the sensor entry's *Download diagnostics* (*Settings → Devices & services → pvvx Thermometer OTA →* the sensor *→ ⋮*) and the log lines containing `pvvx_ota`. Diagnostics redact PINs, keys, Bluetooth addresses (all but the last three bytes), user-chosen names; look through the log before you paste it anyway.

## Slow links

A flash is judged on its first seconds: if fewer than about 15 blocks/s get through (a normal link does 60 and more), the fast connection parameters are requested once more and measured again; if it is still that slow the flash is stopped **before the end marker**, so the sensor keeps its old firmware, and the failure says the rate, the proxy and the signal ("link too slow ... try again later or move the sensor's pairing to a closer proxy"; the usual failed-flash repair issue appears). Before a flash a warning is logged when the proxy it will use hears the sensor below -75 dBm (never a refusal), and the update entity's attributes `expected_proxy` and `expected_proxy_rssi` show which proxy that is.

## Common problems

* **"This sensor has a PIN set and no proxy has a bond with it" / the sensor is not offered any more.** The setup flow adds it as an *ignored* entry so discovery stops asking. Pair it from a proxy ([pin-sensors.md](pin-sensors.md)) or remove the PIN in TelinkMiFlasher, then delete the ignored entry (*Settings → Devices & services → Ignored*) and the sensor is offered again.
* **A PIN sensor that does not answer once or twice.** One silent probe on a bonded link does not start a new pairing; the integration pairs again only after an authentication or encryption error from the sensor, or after two silent probes in a row.
* **"Needs reconfiguration" on a PIN sensor / "pairing lost" / "a PIN was set".** The bond with its proxy is dead and no PIN is stored (or it did not help). Click *Reconfigure* on the notice and enter the PIN (a hand-made proxy setup uses its pair button instead); a proxy that offers `pair_pvvx` pairs it (also for a sensor that got its PIN after it was added; no need to delete the entry). See *Pairing a PIN sensor*.
* **The proxy paired with the PIN, but the sensor still refuses ("could not be paired with its PIN").** This is a problem on the sensor, usually an old pairing entry or old firmware, and trying other proxies does not help (each one adds a bond to the sensor's small table). Fix it once with [TelinkMiFlasher](https://pvvx.github.io/ATC_MiThermometer/TelinkMiFlasher.html) near the sensor:
  1) connect and update the firmware to the latest version, 2) set the PIN to 0 and save, then set your PIN again (this clears the sensor's pairing memory), 3) add the sensor here again.
* **"Pairing package out of date".** Recompile the proxy with the current package (version 3 since this release). The notice clears by itself once the proxy reports the new version; a proxy that is offline gives no verdict.
* **A "could not be paired with its PIN" notice stays after you fixed the sensor.** It is removed when the sensor is added or set up, and when its entry is deleted.
* **"Not reachable via the paired proxy".** The proxy that holds the bond does not hear the sensor right now. Nothing is lost: wait, or bring that proxy closer. After three failed reads in a row the repair issue *paired proxy not available* appears; if the proxy is gone for good (removed, renamed or replaced), choose *Reconfigure* and enter the PIN to pair through another proxy.
* **"Could not connect" / the sensor is unreachable.** pvvx sensors are connectable only part of the time and weak links fail. Check that a Bluetooth proxy hears it well (signal better than about -75 dBm), move a proxy closer and retry. A sensor with a PIN can also refuse every connection while adding it: if it keeps failing and the sensor has a PIN, remove the PIN in TelinkMiFlasher and add it again.
* **Sensor silent after `set_encryption` or a reset to defaults.** Both raise a repair issue. *Advert encryption changed* clears by itself when Home Assistant receives the next reading through BTHome (if it stays, the BTHome entry's bindkey does not match); *settings were reset to defaults* offers the restore in its dialog and clears once the settings are back.
* **Encryption was switched off by a flash.** A flash across firmware 5.7/5.8 (either direction) erases the key on the sensor too; the integration carries it over in memory, and if that fails raises the repair issue *the flash replaced the encryption key*: run `pvvx_ota.set_encryption` with your old key in `key` (BTHome keeps working) or without a key (a new key is generated and returned; enter it in the BTHome entry; this only works while encryption is off, with encryption already on a call without `key` and without `keep_key` is refused). `keep_key` is refused while that issue is open. Otherwise a flash clears the advert-encryption flag but not the key. The integration switches the flag back on by itself (option *Switch BTHome encryption back on after a flash*); if that fails a repair issue says so and the `pvvx_ota.set_encryption` action with your existing key fixes it; if you do not have the key, `keep_key: true` switches the flag on with the key the sensor still holds (the issue clears as soon as a read shows encryption on, however it was switched on). *Restore previous settings* also switches the flag back on when it was on in the saved settings and the key is still there.
* **The flash is slow or fails.** Use a proxy close to the sensor and with a free connection slot. A failed flash leaves the old firmware running, raises the repair issue *firmware update failed* (it clears after the next successful flash, or when a version read shows the latest firmware) and records the error in the diagnostics (`last_flash`). Retry with *Install* or the `flash_latest` action, or with the *Reflash firmware* button (disabled by default; enable it first).
* **The sensor is silent after a flash.** Give it a few minutes; the integration checks again 30 s after the flash. If it stays silent, re-insert the battery.

## Other known issues

* An update can switch off BTHome advert encryption or reset settings (see *After a flash* in [usage.md](usage.md)). Check the BTHome entry afterwards.
* pvvx sensors are connectable only part of the time; "not connectable" errors mean retry in a minute.
* PIN sensors: see [pin-sensors.md](pin-sensors.md).
