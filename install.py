#!/usr/bin/env python3
"""Install the user integration. Never remove state, profiles, vaults or secrets."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

NAME = 'yadisk-omarchy'
ID = 'narmatoff.yadisk'
SRC = Path(__file__).resolve().parent
HOME = Path.home()
OM = HOME / '.config/omarchy'
PLUGIN = OM / 'plugins' / ID
MENU = OM / 'extensions/omarchy-menu.jsonc'
UNITS = HOME / '.config/systemd/user'
LIB = HOME / '.local/lib' / NAME
BIN = HOME / '.local/bin' / NAME
RECEIPT = HOME / '.local/state' / NAME / 'installed.json'
VERSION = RECEIPT.with_name('helper-version')
LEGACY_ENTRY = '\n  "yadisk-omarchy": {"icon":"󱇟","label":"KeePassXC · Яндекс Диск","aliases":["yadisk","keepassxc-sync"],"action":"$HOME/.local/bin/yadisk-omarchy menu"}'
# Match the desktop ID so Omarchy merges the search result with the app.
# Keep the action for direct launches via "omarchy menu summon <alias>".
ENTRY = '\n  "apps.yadisk-omarchy": {"icon":"󱇟","label":"KeePassXC · Яндекс Диск","aliases":["yadisk","keepassxc-sync","yadisk-omarchy"],"action":"$HOME/.local/bin/yadisk-omarchy menu"}'
AUTO = [NAME + '.timer', NAME + '.path']
JSONC_GAP = re.compile(r'(?:\s|//[^\r\n]*|/\*.*?\*/)*', re.S)


def invoke(*args):
    subprocess.run(args, check=True)


def drop_entry(text, entry):
    return text.replace(entry + ',' if entry + ',' in text else entry, '', 1)


def menu_text(original, remove):
    if remove:
        return drop_entry(drop_entry(original, LEGACY_ENTRY), ENTRY)
    if ENTRY in original:
        return drop_entry(original, LEGACY_ENTRY)
    if '"apps.yadisk-omarchy"' in original:
        raise SystemExit('Проверьте omarchy-menu.jsonc. Файл оставлен без изменений.')
    if LEGACY_ENTRY in original:
        return original.replace(LEGACY_ENTRY, ENTRY, 1)
    # Keep comments and user formatting intact, including comments before the root.
    start = JSONC_GAP.match(original).end()
    if '"yadisk-omarchy"' in original or original[start:start+1] != '{':
        raise SystemExit('Проверьте omarchy-menu.jsonc. Файл оставлен без изменений.')
    first = JSONC_GAP.match(original, start + 1).end()
    if original[first:first+1] not in ('"', '}'):
        raise SystemExit('Проверьте omarchy-menu.jsonc. Файл оставлен без изменений.')
    return original[:start+1] + ENTRY + (',' if original[first] == '"' else '') + original[start+1:]


def replace(path, content, mode=0o600):
    if path.resolve() != path:
        raise SystemExit('Установка по символической ссылке запрещена.')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
        os.fchmod(f.fileno(), mode)
    os.replace(f.name, path)


def sources():
    yield SRC / NAME, BIN
    yield SRC / (NAME + '.svg'), HOME / '.local/share/icons/hicolor/scalable/apps' / (NAME + '.svg')
    yield SRC / (NAME + '.desktop'), HOME / '.local/share/applications' / (NAME + '.desktop')
    for src in sorted((SRC / 'vaultsync').glob('*.py')):
        yield src, LIB / 'vaultsync' / src.name
    for src in (SRC / 'systemd').glob(NAME + '.*'):
        yield src, UNITS / src.name
    for lang in ['ru.json', 'en.json']:
        yield SRC / 'i18n' / lang, LIB / 'i18n' / lang
    # Omarchy owns a catalog checkout. Never rewrite or remove its tracked files.
    if SRC == PLUGIN.resolve():
        return
    for lang in ['ru.json', 'en.json']:
        yield SRC / 'i18n' / lang, PLUGIN / 'i18n' / lang
    for name in ['VaultSettings.qml', 'BarWidget.qml', 'manifest.json']:
        yield SRC / name, PLUGIN / name


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(args):
    os.umask(0o077)
    if args not in ([], ['--remove'], ['--activate']):
        raise SystemExit('python3 install.py [--remove | --activate]')
    remove = args == ['--remove']
    if not remove:
        required = ['keepassxc', 'keepassxc-cli', 'cat', 'pgrep', 'systemctl', 'omarchy']
        missing = [name for name in required if not os.access('/usr/bin/' + name, os.X_OK)]
        if not any(os.access(p, os.X_OK) for p in [Path('/usr/bin/rclone'), HOME / '.local/bin/rclone']):
            missing.append('rclone')
        probe = subprocess.run(['/usr/bin/python3', '-IB', '-c',
                                'import gi; gi.require_version("Secret", "1"); from gi.repository import Gio, Secret'],
                               capture_output=True, timeout=10)
        if probe.returncode:
            missing.append('python-gobject + libsecret (Secret-1.typelib)')
        if missing:
            raise SystemExit('Missing dependencies — ' + ', '.join(missing))
    known = json.loads(RECEIPT.read_bytes()) if RECEIPT.exists() else {}
    if remove and not known:
        return
    files = list(sources())
    for _, dest in files:
        if dest.resolve() != dest or (dest.exists() and known.get(str(dest)) != checksum(dest)):
            raise SystemExit('Обнаружен чужой или изменённый файл — ' + str(dest))
    original = MENU.read_bytes().decode() if MENU.exists() else '{}\n'
    updated = menu_text(original, remove)
    system = ['systemctl', '--user']
    if remove:
        invoke(*system, 'disable', '--now', *AUTO)
        invoke(*system, 'stop', NAME + '.service')
        invoke('omarchy', 'plugin', 'disable', ID)
        for _, dest in files:
            dest.unlink(missing_ok=True)
        for folder in [PLUGIN / 'i18n', PLUGIN, LIB / 'vaultsync', LIB / 'i18n', LIB]:
            if folder.exists() and not any(folder.iterdir()):
                folder.rmdir()
        for kind in ('path', 'service'):
            dropin = UNITS / (NAME + '.' + kind + '.d') / '50-selected-vault.conf'
            dropin.unlink(missing_ok=True)
        VERSION.unlink(missing_ok=True)
        RECEIPT.unlink()
    else:
        invoke('omarchy', 'plugin', 'validate', SRC)
        for src, dest in files:
            mode = 0o755 if dest == BIN else 0o600
            if not dest.exists() or checksum(src) != checksum(dest) or dest.stat().st_mode & 0o777 != mode:
                replace(dest, src.read_bytes(), mode)
        replace(RECEIPT, json.dumps({str(p): checksum(p) for _, p in files}).encode())
        invoke(BIN, 'init-status')
    if original != updated:
        replace(MENU, updated.encode(), MENU.stat().st_mode & 0o777 if MENU.exists() else 0o600)
    invoke(*system, 'daemon-reload')
    if SRC != PLUGIN.resolve():
        invoke('omarchy-shell', 'shell', 'rescanPlugins')
    if not remove:
        if SRC != PLUGIN.resolve():
            invoke('omarchy', 'bar', 'put', ID, '--section', 'right')
        if args == ['--activate']:
            status = json.loads((RECEIPT.parent / 'status.json').read_bytes())
            if status.get('code') != 'ok':
                raise SystemExit('Сначала завершите первую сверку.')
            from vaultsync.profiles import current, engine_for
            from vaultsync.settings import update_watch
            active = current()
            engine_for(active)
            update_watch(active)
        replace(VERSION, (json.loads((SRC / 'manifest.json').read_bytes())['version'] + '\n').encode())


if __name__ == '__main__':
    main(sys.argv[1:])
