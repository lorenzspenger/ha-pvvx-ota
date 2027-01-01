# Design notes

Background for contributors: why PIN pairing and the flash speed work the way they do. Measured with a few sensors and ESP32 proxies, so treat the numbers as indications, not guarantees. Firmware references are to [pvvx/ATC_MiThermometer](https://github.com/pvvx/ATC_MiThermometer).

## PIN pairing

pvvx firmware with a PIN asks for pairing and requires an encrypted (secure connections, MITM) link before it serves the config and OTA characteristics. Home Assistant's Bluetooth API cannot answer a passkey request, so the integration cannot pair by itself.

What works:

1. An ESPHome proxy with a generic `ble_client` pairs once. Its address and the PIN come from an API action (`pair_pvvx(mac, pin)`, package `esphome/pvvx_pin_pairing.yaml`); `on_passkey_request` answers with the PIN; the bond lives in the ESP32's flash. The PIN is held in RAM only and zeroed afterwards.
2. Afterwards Home Assistant connects **through that proxy only**, calls `pair()` before its first command (about 0.2 s, this encrypts the link with the stored key) and then reads, writes and flashes as for any sensor. A firmware update of a PIN sensor was done this way.

Decisions and lessons:

- **The path cannot be chosen.** habluetooth's connect wrapper ignores the `BLEDevice` it is given and picks the best-scored path. The integration therefore checks which scanner served the connection (`client._connected_scanner`, a private attribute) and drops the link before sending anything if it is not the bonded proxy ("not reachable via the paired proxy").
- `pair()` on a proxy **without** a bond stalls on the passkey request and leaves that proxy's security manager busy until it reboots. So when a proxy offers `pair_pvvx`, the flow goes to the PIN step instead of probing with `pair()`.
- habluetooth names an ESPHome proxy `<node> (<MAC>)`; the action name is derived from the node name alone.
- `pair_pvvx` removes any old bond for the sensor first: a stale or "Just Works" bond makes the sensor refuse with "insufficient authentication", and pairing then reuses it without asking for the passkey.
- The pairer holds one connection slot, hence the `esp32_ble: max_connections` note. A sensor only takes one connection, so Home Assistant waits for the package's `pvvx pairer busy` entity to go off before it connects. The wait (95 s) is longer than the package's watchdog (90 s), because a run that does not reach the sensor otherwise outlasts the wait and Home Assistant connects while the pairer still holds the link; a result that is still `pairing` after the wait is not finished and is not asked again. Since package version 3 the pairer skips its 20 s hold when the link did not come up, so a miss ends with `no connection` after about 35 s and the one retry (`PAIR_ATTEMPTS`) is reachable.
- The `pairing package out of date` issue is judged when a bonded entry is set up, whenever the proxy's version sensor changes, and at each pairing; a proxy that has no version sensor yet (not loaded, or an old package) gives no verdict at setup.
- The `pin_pairing_failed` issue is deleted when any entry of that sensor is set up and when it is removed, so it cannot outlive a sensor that was added without a PIN.
- The PIN is stored in the config entry (redacted in diagnostics, never logged) so a lost bond can be repaired automatically.
- **Known sensor-side problem:** some sensors accept the PIN pairing, the link is encrypted, and the sensor still answers with status 5 (insufficient authentication) to the first protected write. Three passkey pairings through two proxies behaved the same, so it is not the proxy and not a stale bond on the proxy. It happens on sensors with older firmware or an old pairing entry in the sensor's small bond table; trying more proxies adds bonds and makes it worse. Fix: update the firmware with TelinkMiFlasher, set the PIN to 0 and save, then set it again (this clears the sensor's pairing memory).
- A pvvx flash clears the BTHome encryption flag; the key stays on the sensor, except across the 5.7/5.8 boundary (EEPROM rewrite) where it is replaced. The integration restores the flag when the key survived. Across the boundary it reads the key (command 0x18) in the flash connection, only if encryption is on, keeps it in memory only (never in state, attributes, entry data, diagnostics, logs or issues; dropped after the post-flash check, a failure or a cancel) and writes it back after the version check: up to three attempts (`KEY_WRITEBACK_RETRY`), the key stays in the session until the write-back is confirmed and is dropped on success, on giving up or at the end of the post-flash work. A key write without a reply is read back with 0x18 (read only) in the same connection (`write_key_checked`, also used by `set_encryption`): the intended key counts as written, the old key as "nothing changed", anything else as an error that names no key. If the key was accepted and only the flag write failed, `encryption_restore_failed` is raised, not `encryption_key_replaced` (which blocks the flag-only restore). After a flash across the boundary on a PIN-bonded entry the `pin_erased_after_flash` issue is raised; `set_pin` clears it. The post-flash check itself is persisted as a `verify_pending` marker in the entry data (expected version, flag, timestamp; no secrets), set when the transfer starts and cleared when the check finishes; setup resumes it (a waiting check older than 2 h: dropped; see *Flash session* for the unconfirmed state). If the key cannot be written back (restart, failed write) encryption stays off and the `encryption_key_replaced` repair issue explains how to fix it.

## Which build is flashed

pvvx rebuilds images under an unchanged version number, so `VERSION` does not identify an image. With the option *Offer unverified firmware* off every path (without a version too) takes the pinned image of a verified release: commit, size, SHA-256 and header. With it on, the path without a version takes the file on pvvx's `master`. A version named in a request is always the pinned one if it is verified. What the sensor runs cannot be told apart, so nothing offers a rebuild; the settings carry-over goes by version number and applies to a different build of a known version too.

A weekly workflow (`.github/workflows/rebuild-check.yml`, `scripts/check_rebuilds.py`) compares `master` with the pins of the newest verified release, because a rebuild is otherwise invisible. The release is moved to another build only after it was tested on a sensor ([release-checklist.md](release-checklist.md#when-pvvx-rebuilds-a-version)).

## Flash session

All state of one flash lives in one `FlashSession` (`flash_session.py`), owned by the sensor's `ConfigStore` (`store.session`, one per sensor) and driven by the update entity. It exists from the settings snapshot until the post-flash version check has finished. It holds the expected version, the unverified flag, the key carried across the 5.7/5.8 boundary (memory only, not in the repr) and the coefficients carried with it (memory, and the entry data under `carry_calib` next to `verify_pending`; not secret), the check's timer and task, the persisted `verify_pending` marker, and what unloading needs to know: the transfer task, whether the end marker was sent, whether the entity is gone.

- **A new flash and the one before:** `_async_flash` refuses, after taking the slot and before any connection, only while the previous flash's check is pending or running (a session exists, is not transferring and is not in the state `unconfirmed`); that ends by itself. A new flash over an **unconfirmed** outcome is allowed: the pre-flash read drops the old unconfirmed state (memory, issue, marker) without settling it, `begin_flash(inherit=True)` keeps the existing snapshot (taking one only if none exists) and moves the key and coefficients the old session still carries into the new one (`session.inherited`, so `prepare_carry` does not clear them), and the new flash's own check decides. The quiet period is one field, `ConfigStore.quiet_until` (`start_quiet`, `quiet_left`, `wait_quiet`; the session's `start_quiet` only forwards). A flash, the first read, Refresh and a batch of settings writes wait for it, at most `POST_FLASH_QUIET` (the flash shows the entity as in progress); the poll skips its read instead. Nothing is refused for it, and the post-flash work itself does not wait. `end_session` cancels a running check task (unless it is the current one), and a check whose session is no longer `store.session` returns at once: it never clears the marker of, or works on, a newer flash.
- **Version comparison:** the check compares the version it reads with the expected one. `exact` (the flash goes to a release older than the installed one) needs equality; otherwise a version at or above the expected one counts. Any other version logs a warning, raises `flash_failed` ("after the flash the sensor reports V… instead of V…") and skips `flash_unconfirmed_cleared` and `async_after_flash`. A local file has no expected version: any answer counts.
- **Unconfirmed state:** when the 8 attempts fail, or the check returns early on a pairing error, the `verify_pending` marker is kept with `state: "unconfirmed"`, `expected` and `exact` (no secrets), and the entity keeps `_unconfirmed` (restored from the marker at setup, no check is scheduled). While the process lives the session stays with its state `unconfirmed` and keeps the carried key and coefficients (memory only), so a later settling read still writes them back; it ends when the read settles the flash or a new flash takes over. The next fresh read settles it, once: from `_store` (the entity's own read) or `_cfg_changed` (any `set_raw`, evaluated only when `ConfigStore.read_seq` moved, so a notification about the old block settles nothing). The expected version (or any version for a local file) clears `flash_unconfirmed` and runs `async_after_flash`; another version raises `flash_failed`. Either way the marker is cleared. A marker in this state is not dropped by the 2 h limit: it is only a note that a read is owed, nothing waits on it, and dropping it would leave the encryption flag and the settings check undone for good. After a restart the carried key is gone, so across the 5.7/5.8 boundary the after-flash work ends in `encryption_key_replaced`.
- **Which sensor is flashing:** `Shared.flashing_address` holds the address of the sensor whose image is going over (`Shared.flashing` is true for any sensor). `Shared.set_flashing` notifies the stores of all sensors. Availability, *Restore settings from before the last flash or reset* and the stranded-key check are per sensor (`ConfigStore.flashing`); configuration writes, refresh and the buttons stay blocked for all sensors while any flash runs.
- **Unload or removal during a flash:** before the end marker the transfer task is cancelled (the sensor only applies an image after the end marker, so it keeps its old firmware); the unload waits briefly for the connection and the lock to be released, and the marker is cleared. After the end marker the transfer is not cut off: it ends on its own, writes nothing for the unloaded entry (nothing is scheduled, no marker or issue is written for a removed entry), and the `verify_pending` marker resumes the check at the next setup. The carried key does not survive that, as after a restart.
- **Carry-over in one connection (N2).** After the version read, `async_after_flash` runs `_carry_over`, which fills a `_CarryWork` (key, whether the flag is wanted, coefficients, the settings that differ) and calls `_carry_attempt`: one connection that writes the key (read back when the reply is lost, `write_key_checked`) and the flag, the coefficients, the settings and then sets the clock as its last step. A failing step does not stop the next one. `_carry_retried` repeats the connection for what is still missing, up to `1 + len(KEY_WRITEBACK_RETRY)` times, and the key stays in the session until `key_done`. Permanent outcomes (a chip type that differs, firmware without the coefficient command, a refused or clamped setting) are not retried. Nothing passes a `clock=` parameter any more. The non-boundary flag restore (`_restore_encryption`) keeps its own connection.
- **The configuration block is carried byte by byte.** The snapshot keeps the whole block (`"block"` hex); `cfgmod.carry_block` writes back, onto the new firmware's block, bytes 2-3 (flags; the encryption flag stays with the key write-back), 6-10 and 12 (intervals, TX power, latency, LCD step, averaging), and bytes 4-5 (flg3 with the advertising delay, `event_adv_cnt`) only when both versions are 5.1 or newer; byte 11 (hardware) stays the new firmware's. It needs both versions in `VERIFIED_VERSIONS`; a snapshot without `"block"` falls back to the field-based write-back, and the exposed fields are applied on top. Trigger, reed-switch and the name are separate commands and not carried; the comfort parameters are (next note).
- **The key is written whether or not the option is on (B3).** The option *Switch BTHome encryption back on after a flash* only decides about the flag in the carry-over; the old key is always written back, so the sensor never keeps a random key nobody knows.
- **The tick step travels with the coefficients.** Before a boundary flash `_carry_step_read` reads command 0x24 in the same connection (boards with time adjust only) and keeps a step that is not nominal and within `MIN_STEP..MAX_STEP` in the session and in `entry.data["carry_step"]` (dropped together with `carry_calib`). `_carry_attempt` writes it once after the settings and before the clock set and compares the reply (INFO, or a WARNING on a mismatch); it is not part of `_CarryWork.finished`, raises no repair issue and goes along only when the connection is repeated for other work.
- **The comfort parameters travel the same way.** `_carry_comfort_read` (in `prepare_carry`, same connection) reads command 0x20 on a verified version from `comfort.MIN_VERSION` (0x42; the command, struct and defaults are unchanged from 4.2 to 5.9, see carry-remaining-research.md) unless the services bitmap says there is no screen; a reply without parameters (`0x20 0xFF`) or the defaults carry nothing. The 8 bytes are kept in the session and in `entry.data["carry_comfort"]` (hex, dropped with the other carried values). `_carry_comfort_step` writes exactly 8 bytes after the settings and compares the reply (the RAM state); it is part of `_CarryWork.finished`, so a failed connection is retried, but a reply with other values or without parameters sets `comfort_lost` (no retry). Whatever is not done at the end raises the repair issue `comfort_not_carried` with the lost limits (also when the check is dropped as too old); Restore does not know the comfort parameters, they are not part of the snapshot.
- **The coefficients survive a restart (B2).** `FlashSession.set_carry_calib` writes them (hex, sensor id and chip type, `calib.dump`) to `entry.data["carry_calib"]`; `clear_carry` removes them, which every end of a session does. After a restart the resumed check finds no session carry and `_carry_over` loads them from the entry data (`calib.load`). A marker dropped as stale, or coefficients that could not be written, raise the repair issue `calibration_not_carried` (it names the offsets and is fixable: Submit writes them) and move the data to `entry.data["lost_calib"]`, which stays until written, ignored or an offset is set by hand. A new flash over an unconfirmed one loads `carry_calib` into its session (`begin_flash(inherit=True)`), and a flash that fails before the end marker puts the unconfirmed state, the key and the earlier snapshot back. The key is never persisted.
- **A flash that fails before the end marker drops `pending_key` (N8)** (`forget_pending_key` in the flash's `finally`), unless the session inherited an earlier unconfirmed flash's carry.

## OTA speed

The first implementation needed about 130 to 145 ms per 16-byte block (about 7 blocks/s, 15 minutes or more per flash). Findings:

- The sensor requests 20 ms interval and latency 49 about 1 s after connecting (`ble.c`); Bluedroid on the proxy accepts that request, which overrides the proxy's own 7.5/10 ms parameters. Latency 49 turns off during OTA only on the sensor side.
- **Asking the proxy for fast parameters after that request** (`set_connection_params(6, 6, 0, 600)`: 7.5 ms, latency 0) made a flash about 8 times faster. It is requested right before the OTA start, again about 2 s after the connect and once after the start command. Failures or missing support (proxies before ESPHome 2026.10) are logged and ignored.
- Data blocks go out as write-without-response with a status read every 8 blocks (`ota.DATA_RESPONSE`, `ota.OTA_STATUS_EVERY`). Error 143 (`GATT_CONGESTED`) on a write or status read is Bluedroid TX-buffer congestion on a shared proxy: the already-enqueued no-response write is not resent, the transfer pauses briefly to drain (`CONGESTED_DRAIN`), status reads retry up to `CONGESTED_STATUS_RETRIES` times (and once on a transient timeout while still connected), and the burst window steps down toward `CONGESTED_MIN_WINDOW` with small inter-block pacing (`CONGESTED_PACE_STEP` up to `CONGESTED_PACE_MAX`).
- With 7.5 ms the steady state is about 12.7 ms per block (60 to 80 blocks/s), i.e. a flash of about 5,350 blocks takes roughly 70 to 95 s. TelinkMiFlasher measured 25 to 45 ms per block in a browser.
- Short periodic dips (a few hundred ms) remain. Candidates: the sensor's flash page erase every 4 KiB (every 256 blocks) and the proxy's scan duty cycle / Wi-Fi coexistence (`connection_scan_window` lower on the proxy may help). Not settled.
- **Weak links are uniformly slow, not dippy**: a sensor at -78 dBm through a far proxy ran at 2 blocks/s (about 460 ms/block) and would have needed over 40 minutes. Hence the **throughput probe**: after the first windows, fewer than about 15 blocks/s means the fast parameters are requested once more; if it is still that slow the flash is stopped before the end marker, so the sensor keeps its old firmware and the battery is not wasted. A PIN sensor cannot switch to a closer proxy (its bond is on one proxy); re-pair it through a closer proxy instead.

## Status read interval

The status is read after every 8th block, as pvvx's TelinkMiFlasher does (`ota.OTA_STATUS_EVERY`, not configurable). Measured on one sensor (board TS0201) through one ESPHome proxy at -75 to -91 dBm:

| Blocks between status reads | Result |
| --- | --- |
| 8 | 113 s |
| 10 | 103 s |
| 12 | 87 s |
| 16 | aborted after 22 s ("status read timed out") |

- Status reads take about 99 % of the transfer time (about 0.18 s each).
- 16 and 32 also failed in the original tuning.
- 8 is kept because pvvx's TelinkMiFlasher uses it.
- Before a proxy restart, the same proxy aborted five flashes with "status read timed out" at -49 to -84 dBm; after the restart all runs at 8 to 12 worked.

## Development
The design background for PIN pairing and flash speed is in the sections above. Contributions are welcome.

```
uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy && .venv/bin/pytest
```
Protocol code lives in `custom_components/pvvx_ota/ota.py` (no HA imports), ported from pvvx's `utils/ble_ota.py`.

## Private Bluetooth internals
Home Assistant has no supported way to say "connect through this proxy" or to ask which proxy a connection runs through, and a PIN sensor only answers through the proxy that holds its bond. All private access is in one module, [`bt_internals.py`](../custom_components/pvvx_ota/bt_internals.py): a client subclass that replaces habluetooth's `_async_get_best_available_backend_and_device` with "the paths of the paired scanner only", and a read of the connection's `_connected_scanner`. If a Home Assistant release removes either, the integration logs one warning and connects the normal way; a connection to a PIN-bonded sensor whose proxy cannot be verified is refused before anything is sent. `tests/test_pin_bond.py` simulates both attributes missing.

Some PIN sensors may still refuse the first protected write after a correct pairing; see the [known issue](pin-sensors.md#known-issue-the-sensor-refuses-after-a-correct-pairing).

## Background moved from the usage page

- **Discovery and the config flow.** Discovery matches `ATC_*` names, service data 0x181A (pvvx custom format) and 0xFCD2 (BTHome v2, shared with Shelly BLU and others). An advert is offered only if its name is `<MODEL>_<6 hex>`, it is the 0x181A format, or the MAC starts with `A4:C1:38`: passive proxies never see the name, and encrypted BTHome hides the payload. The manual picker lists every BTHome or 0x181A device. Only the confirm step connects, and it sends pvvx's configuration command 0x55 (no answer or no pvvx characteristic means "not a pvvx device").
- **The installed version needs a GATT connection.** pvvx's BTHome beacon carries no firmware-version object (checked in `bthome_beacon.[ch]`) and its 0x180A strings are stock-compatible, so the version is read from the configuration block and kept in the config entry. `firmware.json` stores the version byte in decimal (89 = 0x59 = V5.9, file `_v59`).
- **Devices.** Since Home Assistant 2026.10 a device belongs to exactly one config entry, so the update entity is attached to the existing BTHome device (found by its Bluetooth address) instead of creating a second one. If there is no BTHome device the integration creates its own and re-links the entities when a BTHome device appears or falls back when it is removed. The entity `unique_id` never changes, so entity ids and history survive.
- **Layouts.** pvvx's `python-interface` is out of date for 4.7 and later (it still has the temperature/humidity offsets where the firmware now has `flg3` and `event_adv_cnt`), so the layout comes from the firmware sources (`src/app.h`), see [version-layouts.md](version-layouts.md). The offsets live in the sensor-coefficient command `0x25` (firmware 4.8 and later) and are relative to the chip's factory value, which the integration takes from its own table.
- **Where a flash can stop.** The integration checks signature, size, header length and board before it connects, but does not compute the image CRC itself: the sensor checks it after the last block and refuses a bad image (it keeps the old firmware). Only a real disconnect after the end marker counts as the sensor rebooting. A link that stays up and silent for the supervision timeout we ask for plus a margin ends the flash as unconfirmed, and the version check afterwards decides.
- **Dangerous settings.** Setting the advertising type away from BTHome, the PHY switches, encryption and the PIN all follow the normal write rules (verified firmware only, read back, one operation at a time, never during a flash) and are opt-in.

### Result of candidate A: clearing the PIN over the pairing link (tested on a sensor that refused every re-encrypted link)
- `pvvx_clear_pin` (package action) paired through one proxy (passkey answered, `auth complete` about 10 s after the link opened) and 5 s later wrote
  `70 00 00 00 00` to 0x1F1F on that same link. ESPHome logged no write error and the link was closed 3 s later; the proxy reported `pin clear sent`.
- Afterwards the sensor was added in Home Assistant through a plain, unencrypted connection and no PIN step: the PIN was gone and the pairing table was
  empty (the zero-to-non-zero toggle erased it, as in the firmware source). **A write on the freshly authenticated pairing link is accepted although
  the same sensor refused every later re-encrypted link (status 5).** That fits hypothesis 2 above (the live pairing result is honoured, the record
  reloaded from flash is not) and it is the remote equivalent of "PIN 0, then PIN again" in TelinkMiFlasher.
- The `70 01` reply itself was not captured (no notification subscription on that link); success was judged from the missing write error and from the sensor
  answering unencrypted afterwards. Battery was 83 % (above the ~40 % limit pvvx names for flash writes).
- Not yet tried: setting the PIN again and then pairing on the clean table (the second half of the procedure).
- Later tests on other sensors showed two weaknesses, now fixed in the package: a failed connect could leave the run hanging with the busy flag set (a
  90 s watchdog now ends it with `timeout`), and `pin clear sent` was reported although the link had dropped before the write (esphome logged "Cannot
  write to BLE characteristic - not connected"); it now needs the link to be open at the write, otherwise the result is `clear not sent`.

- **The settings snapshot is settled after one comparison.** `take_snapshot` stores `settled: false, compared: false` in the entry with the fields. The first comparison is `_first_comparison`, called at the end of `_update_settings_issue` (post-flash check, after the 5.7/5.8 write-back in `_carry_over`) and at the end of `async_reset_defaults`: a match settles the snapshot, a difference sets `compared` and leaves `can_restore` true. A later read that finds no difference (`_clear_fixed_issues`), a successful `async_restore` or an ignored settings repair (`async_watch_issues`, from `EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED` with a `dismissed_version`) settles it too. `can_restore`, `_fields_differ` and `_crypto_lost` are false while settled, so no later change, whoever made it, brings Restore or the repairs back, and a restart needs no read. A flash over an unconfirmed one (`begin_flash(inherit=True)`) resets both flags. A snapshot without the flag (older versions) is migrated in `ConfigStore.__init__`: settled, unless a settings repair of the sensor is open and not ignored.

## Timeouts and limits

| What | Value |
|---|---|
| Connect, all retries and proxies | 25 s |
| One GATT write or configuration command | 10 s |
| Whole flash | 90 minutes |
| Image size | at most 128 KiB (BLE OTA); larger images need the web flasher |
| Data blocks | 16 bytes, write without response, a status read every 8 blocks |
| Slow-link stop | below 15 blocks/s, judged after the first 3 s of data |
| After the end marker | the sensor must drop the link; a link that stays up and silent for 10 s ends the flash as unconfirmed, a sensor that keeps answering with status 0 for about 8 s did not reboot |
| Quiet period after a flash or a reboot | 30 s |
| Post-flash version check | after 30 s, 8 attempts, 30 s apart |
| Queue wait | 2 hours |
| Settings writes | batched within 2 s |
| Automatic clock tolerance | 60 s (5 s on sensors that do not report the last set) |
| First read retries | after 5, 15 and 60 minutes |
| Firmware list | cached 6 hours, refreshed every 12 hours, at most every 10 minutes; while there is none it is retried after 1, 5 and 15 minutes |

## Clock drift details

Implementation notes for the clock drift calibration described in [usage.md](usage.md#clock).

* The new tick step is the old one multiplied by sensor time divided by real time, limited to the range of the time-adjust command (16 timer ticks per ppm, about plus/minus 2048 ppm).
* The sensor's clock keeps running during a connection, so the host time is taken at the moment of the read, and the new time is taken at the moment of the write.
* Whether a board has the time-adjust service is read from the sensor's service list (firmware 4.7 and later) or, on older firmware, concluded from the clock reply. While this is not known yet the *Clock drift* sensor is created as before; an entity that exists on a board without it is removed when the integration is next reloaded or Home Assistant restarts, after the first read has found out.

