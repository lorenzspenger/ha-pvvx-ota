# Glossary

Words used in the documentation and in the integration's messages. Back to the [README](../README.md).

**Bond.** The pairing key that a PIN-protected sensor and an ESPHome proxy exchange when the proxy enters the PIN. The proxy stores it in its flash and encrypts every later connection with it, so a PIN sensor can only be reached through the proxy that holds its bond. Details: [pin-sensors.md](pin-sensors.md).

**Carry-over.** What the integration writes back after a flash across firmware 5.7/5.8, because that flash erases the sensor's stored data: the encryption key, the temperature and humidity calibration, the clock tick step, the comfort parameters and the saved settings. See *After a flash* in [usage.md](usage.md#after-a-flash).

**End marker.** The last command of a flash, sent after all data blocks. Before it the sensor still runs its old firmware, so a flash that is stopped earlier (for example by a slow link or by unloading the entry) changes nothing. After it the sensor checks the image and, if it is good, restarts with the new firmware, so the integration no longer cuts the transfer and the version check decides the result. See [troubleshooting.md](troubleshooting.md).

**The 5.7/5.8 boundary.** A flash from firmware 5.7 or older to 5.8 or newer, or the other way round, erases everything the sensor stored: encryption key, calibration, settings, PIN. The sensor then starts with defaults and a new random key. The integration carries over what it can (see *carry-over*); the trigger and reed-switch settings and the device name return to the new firmware's defaults.

**Proxy.** An ESPHome Bluetooth proxy: a small ESP32 device that relays Bluetooth connections to Home Assistant. A flash needs a proxy with active connections that hears the sensor well (better than about -75 dBm), or a local adapter that can connect.

**Settled.** A saved copy of the sensor's settings (taken before a flash or a reset to defaults) is settled once it has been compared with the sensor's settings after the flash or reset: if they matched, it is dropped; if they differed, it stays until you restore it or choose *Ignore* in the repair issue. After that nothing is compared any more. The same word is used for an unconfirmed flash: the next successful read of the sensor settles it. See *When the saved settings stop counting* in [usage.md](usage.md#after-a-flash).

**Checked build.** The one file of a verified release that the integration knows by its SHA-256. pvvx rebuilds releases under the same version number; the checked build is what is flashed unless the sensor option *Offer unverified firmware* is on.

**Verified firmware.** The firmware versions 4.2 to 5.9, whose settings layout was compared with pvvx's sources. They get the full settings and the automatic checks after a flash. Any other version gets the update entity only, and by default the update entity does not offer a newer release that is not verified, except beta firmware while the *Beta firmware* switch is on (the sensor option *Offer unverified firmware* changes that). See [supported-devices.md](supported-devices.md).
