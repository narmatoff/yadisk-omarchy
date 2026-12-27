# Changes

## 0.3.1

- If a read fails during a temporary network outage, the helper waits three seconds and retries it once before warning. The retry never replays an upload, move or deletion.
- The widget shows the network failure category in English or Russian. The user service logs only fixed operation, reason and result labels so a transient failure can be investigated after recovery. See the [English](README.md#network-failures) and [Russian](docs/README.ru.md#если-диск-недоступен) instructions.

## 0.3.0

### Upgrading from 0.2.x

The helper now requires PyGObject (`python-gobject` on Arch) and the libsecret `Secret-1.typelib` bindings. The installer checks these dependencies without installing packages. Update the helper along with the widget. Existing connection keys, profiles and vault histories are reused. See the [English](README.md#upgrade-from-02x) and [Russian](docs/README.ru.md#обновление-с-02x) upgrade instructions.

### Keyring access and recovery

- Each sync cycle that needs credentials uses one libsecret session and reads the configuration key at most once. Each rclone process gets a fresh anonymous pipe. The helper no longer runs `busctl` or `secret-tool` or polls `Collection.Locked`.
- A service restart, key deletion or keyring lock invalidates the session. Background checks never request an unlock. An interrupted upload keeps its journal for recovery on the next authorized run.
- The widget distinguishes keyring errors, configuration problems and Disk authorization failures. Repeated access failures delay background checks by 1, 2, 5, 10 and then 15 minutes. **Retry now** and `yadisk-omarchy retry` allow an immediate check after access returns.
- Trial setup can resume after a failed initial readback. The timer and save watcher start once the first comparison succeeds.
- The launcher appears under **Apps**. The installer migrates the original menu entry and preserves its direct aliases.

### Validation and limitations

The isolated ARM64 suite covers service loss during reads, staging and both server moves, plus keyring relocking, recovery, competing edits and backup integrity. A separate Yandex Disk trial during 0.3.0 development verified transfers in both directions, merging and recovery after stopping a disposable keyring daemon. The original GNOME Keyring crash was not reproduced. This release reduces exposure to the suspected trigger.

The live trial used one computer and one account. Keep an independent backup and edit on one device at a time. The remote name can briefly be absent during publication. Other clients can still overwrite files independently.
