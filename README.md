# KeePassXC · Yandex Disk for Omarchy

[Русская инструкция](docs/README.ru.md) · [Release notes](CHANGELOG.md) · [MIT license](LICENSE)

Sync one encrypted KeePassXC database with an existing file on Yandex Disk. Choose the account, the remote `.kdbx` and a local folder from the Omarchy bar. Use **Check and open** before editing. After saving, wait for **Copies match** and a fresh timestamp before switching devices.

![The status menu and vault settings with illustrative data](preview.png)

**Experimental.** Tested on Omarchy 4.6.1 ARM64 with KeePassXC 2.8.0 and rclone 1.76.1. Start with a disposable vault and keep an independent backup. A second physical device and a shared folder across different accounts still need testing. Use one device at a time. Other clients can overwrite files on their own, and the vault name can briefly be absent during a transfer.

## Upgrade from 0.2.x

Version 0.3.0 uses libsecret through Python GI. Check that the system Python can import the bindings before updating. The existing connection key, encrypted profile, vault and backups remain usable.

```bash
/usr/bin/python3 -IB -c 'import gi; gi.require_version("Secret", "1"); from gi.repository import Gio, Secret'
```

1. Let the current transfer finish. Keep any unfinished upload journal and temporary cloud files in place.
2. For a Git-managed plugin, run `omarchy plugin update narmatoff.yadisk`, then click **Install sync helper** in the updated widget. For a manual installation, run `python3 -B install.py` from the updated source directory. Updating the widget alone leaves the old worker in place.
3. Run `yadisk-omarchy status`. If access failed, follow [keyring recovery](#keyring-access-and-recovery-in-030). Check for a fresh **Copies match** timestamp before editing. A paused profile stays paused.

## Install

Use Omarchy with Quickshell, Git, Python 3.11 or newer, KeePassXC including its CLI, rclone, procps-ng, systemd user services, PyGObject (`python-gobject` on Arch), libsecret with `Secret-1.typelib` and an unlocked Secret Service keyring such as GNOME Keyring. The keyring must be available while KeePassXC is closed. The plugin looks for rclone in `/usr/bin` and `~/.local/bin`. The installer checks the system Python bindings and does not install packages.

```bash
omarchy plugin add https://github.com/narmatoff/yadisk-omarchy.git --enable
```

1. Click the cloud lock on the bar and choose **Install sync helper**. This installs a user command, Python modules, a menu entry and user systemd units. It leaves the plugin checkout under Omarchy's control.
2. Choose **Set up trial vault** to create a disposable database and a control file in a new folder on Disk. **Trial password** displays the generated password in a terminal. If the first download is interrupted, restore access and choose **Set up trial vault** again. An existing trial profile is reused. To select your own database, open **Settings**.
3. Add a connection and give it a local name. Check the selected account in the private browser window. **The OAuth permission covers the entire Disk of this account.** Consider a dedicated account with access only to a shared vault folder. The OS keyring stores the configuration key. The normal sync service never needs the password of an existing vault.
4. Browse folders on Disk or enter a path such as `Vaults/Passwords.kdbx`. If a listing exceeds 16 MiB or 4,000 entries, enter the path directly. Select a dedicated local folder you own. Avoid symlinks, shared writable directories and overlapping sync services. An existing local database must be private to your user (mode `0600`).
5. Choose **Check copies**. Review the paths and the comparison. **Enable sync** rechecks the files, downloads a missing local copy without replacing anything, or records a match. Different copies are preserved for manual merging. Selecting a profile does not write to Disk.

The helper can also be installed or updated explicitly from the plugin directory with `python3 -B install.py`. If the bar still shows old actions after a plugin update, run `omarchy restart shell`.

## Everyday use

Use the bar widget or open **Apps** with **Super + Alt + Space** and search for `yadisk`. Right-click the widget for a manual check when sync is enabled. **Pause** waits for an active transfer to finish. The timer checks at login and approximately every minute. A systemd path unit also watches for saves. Each online comparison reads the whole encrypted file. Check the data cost for large databases or metered connections.

- **Update available** means an incoming version is waiting. Exit KeePassXC completely, including the tray. The service checks again before replacing the local file. It conservatively waits for any KeePassXC process to exit.
- **Merge both copies** means both versions have been archived and writes are paused. Choose **Show both copies**. Open the current local database, merge the archived `disk.kdbx` using KeePassXC, review changes and deletions, and save. Choose **Send merged vault**. If Disk has changed again, the helper preserves the new pair.
- **File missing** stops transfers. Restore the missing copy from a verified source before resuming. Deletions do not propagate.
- **Offline** allows opening the local copy with a warning. A successful byte comparison verifies transfer integrity. Only KeePassXC can authenticate and open a vault.

## Network failures

During a comparison, the helper waits three seconds and retries one failed metadata request or download after a timeout, DNS failure, connection loss or server error. The widget stays in **Checking copies**. There is one extra request per comparison, including recovery. Uploads, moves and deletions never get this automatic retry. Rate limits, certificate failures and unrecognized errors go straight to the normal warning.

If the comparison fails, the widget shows a short reason and keeps the last successful comparison time. `yadisk-omarchy status` includes `network_reason` while offline. To inspect recent network events even after recovery, run

```bash
journalctl --user -u yadisk-omarchy.service --since today --no-hostname --no-pager -g '^network '
```

Each event has a fixed operation, reason and result. The helper excludes raw errors, URLs, paths, credentials and vault contents. `recovered` means the retried request succeeded. Check **Copies match** and its timestamp to confirm the whole comparison.

## Keyring access and recovery in 0.3.0

The worker uses one Secret Service connection and reads the configuration key at most once per cycle. Each rclone command receives a separate, single-use anonymous pipe via `--password-command`. The key stays out of arguments, the environment, logs and files. The worker drops the key at the end of the run. The trial password has its own entry.

Background checks never request an unlock or show a password prompt. If the keyring locks or the service restarts, the worker stops issuing commands with that key. Leave any `upload.json`, `.pending` and `.previous` files in place. An interrupted transfer is checked for recovery before the next ordinary sync.

- **Keyring locked** — unlock the keyring in your system password manager, then choose **Retry now** or run `yadisk-omarchy retry`. A normal login can also unlock a login keyring.
- **Secret Service unavailable** — check that your login session has a running Secret Service provider, then retry.
- **Connection key not found**, **Multiple connection keys found** or **Cannot open the connection configuration** — preserve the encrypted configuration and check the original keyring and account. The helper will not generate a replacement key for saved connections.
- **Check Yandex Disk authorization** — check account permissions and sign in again through Settings if needed.

After repeated access failures, the timer and save watcher wait at least 1, 2, 5, 10 and then 15 minutes between attempts. The panel shows the earliest automatic retry time. The next timer tick or save can occur later. The profile's `retry.json` contains just the error code, attempt count and retry time. A manual check bypasses the delay once. Pause, missing-file and conflict protections still apply. **Open local copy** remains available, but that copy may be stale.

## How uploads work

The helper needs permission to create, rename and trash temporary files in the same Disk folder. It checks an encrypted upload under a random `.omarchy-….pending` name. It then moves the current file to `.omarchy-….previous` and compares those exact bytes with the local backup of the expected cloud version. If they differ, it tries to put the displaced version back and stops for a merge. Otherwise it moves the staged file into the vacant name and reads it back. Both moves use [rclone's Yandex server-side move](https://github.com/rclone/rclone/blob/v1.76.1/backend/yandex/yandex.go#L798-L818) with overwriting disabled. A file created by another writer at that name wins. Verified temporary copies go to Disk's trash.

This sequence can take several minutes. The vault keeps its path but may acquire a different file ID. Avoid clients that propagate deletions or depend on a permanent file ID. If a transfer is interrupted, leave the temporary files and the local `upload.json` journal in place. The next sync attempts to restore the displaced file only if the name is vacant. If several writers race, an extra `.previous` may remain on Disk. Keep it until you have checked all copies in KeePassXC.

## Files and recovery

The helper compares SHA-256 digests with the last confirmed common version. It checks the KDBX 3 or 4 envelope and accepts files up to 64 MiB. It keeps ten ordinary snapshots and retains conflict pairs separately without automatic expiry.

| Location | Contents |
|---|---|
| `~/.config/yadisk-omarchy/` | Profile, local account labels and encrypted rclone configurations |
| `~/.local/share/yadisk-omarchy/` | Trial vault and trial data |
| `~/.local/state/yadisk-omarchy/` | Status, installation receipt and trial history. Each selected vault has a separate directory under `vaults/` for history, retries, upload journal, backups and conflicts |
| `~/.local/bin/yadisk-omarchy`, `~/.local/lib/yadisk-omarchy/` | Command and Python helper |
| `~/.config/systemd/user/yadisk-omarchy.*` | User service, timer, path unit and selected-folder overrides |
| `~/.config/omarchy/extensions/omarchy-menu.jsonc` | Apps entry and direct menu aliases |
| `~/.local/share/applications/yadisk-omarchy.desktop`, `~/.local/share/icons/hicolor/scalable/apps/yadisk-omarchy.svg` | Application launcher and icon |

Pause sync, open **Backups** and restore a snapshot under a new name in a separate private directory. Open and check the result in KeePassXC before merging or resuming.

```bash
yadisk-omarchy pause
mkdir -p -m 700 "$HOME/KeePass-Recovery"
yadisk-omarchy restore "/absolute/path/to/snapshot.kdbx" "$HOME/KeePass-Recovery/Restored.kdbx"
```

## Remove

Stop and remove the helper **before** removing the catalog checkout. Disabling the widget alone leaves the user service running.

```bash
cd "$HOME/.config/omarchy/plugins/narmatoff.yadisk"
python3 -B install.py --remove
cd "$HOME"
omarchy plugin remove narmatoff.yadisk
```

Profiles, encrypted credentials, keyring entries, vaults, archives and cloud files remain available for recovery. Revoke the app's authorization in Yandex if you no longer need it.

## Local checks

```bash
python3 -B -m unittest discover -q
omarchy plugin validate "$PWD"
desktop-file-validate yadisk-omarchy.desktop
systemd-analyze --user verify systemd/yadisk-omarchy.*
```

The automated suite uses temporary files, local rclone storage and an isolated KeePassXC instance. Native tests require `dbus-run-session` and `gnome-keyring-daemon`. They start private buses without service activation and stop only disposable test daemons with their own home and control directories. No Yandex account is required. Unit verification expects an executable helper at `~/.local/bin/yadisk-omarchy`.

**Live test warning.** `tests/live_trial.py` is excluded from test discovery. It writes to the active trial on a real Disk. Only run it with a fresh disposable trial in an isolated profile, with automatic sync disabled. It does not remove cloud files.
