"""Exercise a fresh Omarchy-managed checkout without touching the user's shell."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import install
from vaultsync.access import RCLONE


class CatalogInstall(unittest.TestCase):
    def test_menu_preserves_jsonc(self):
        original = '// Example { }\r\n{ /* items */ "local": {"label": "A"} }\r\n'
        added = install.menu_text(original, False)
        self.assertIn(install.ENTRY + ', /* items */', added)
        self.assertEqual(install.menu_text(added, True), original)
        with self.assertRaises(SystemExit):
            install.menu_text('{/* unclosed comment', False)
        with self.assertRaises(SystemExit):
            install.menu_text('{"yadisk-omarchy": {"action": "local"}}', False)

    def test_checkout_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            om = home / '.config/omarchy'
            src = om / 'plugins' / install.ID
            src.mkdir(parents=True)
            for name in ('manifest.json', 'BarWidget.qml', 'VaultSettings.qml', install.NAME, 'install.py'):
                shutil.copyfile(install.SRC / name, src / name)
            for name in ('i18n', 'systemd', 'vaultsync'):
                shutil.copytree(install.SRC / name, src / name, ignore=shutil.ignore_patterns('__pycache__'))
            menu = om / 'extensions/omarchy-menu.jsonc'
            menu.parent.mkdir()
            original = '{\n // retain user configuration\n "local": {"label":"Local"}\n}\n'
            menu.write_text(original)
            state = home / '.local/state' / install.NAME
            binary = home / '.local/bin' / install.NAME
            binary.parent.mkdir(parents=True)
            (binary.parent / 'rclone').symlink_to(RCLONE)
            units = home / '.config/systemd/user'
            def snapshot():
                return {p: hashlib.sha256(p.read_bytes()).digest() for p in src.rglob('*') if p.is_file()}
            before = snapshot()
            def invoke(*args):
                if args[0] == binary:
                    subprocess.run(args, check=True, env=dict(os.environ, HOME=temp))
            previous_mask = os.umask(0o077)
            try:
                with patch.multiple(install, HOME=home, SRC=src, OM=om, PLUGIN=src, MENU=menu,
                                    LIB=home / '.local/lib' / install.NAME, UNITS=units, BIN=binary,
                                    RECEIPT=state / 'installed.json', VERSION=state / 'helper-version',
                                    invoke=invoke):
                    install.main([])
                    install.main([])
                    self.assertEqual(before, snapshot())
                    self.assertTrue(binary.is_file())
                    self.assertTrue((units / 'yadisk-omarchy.service').is_file())
                    self.assertEqual(menu.read_text().count(install.ENTRY), 1)
                    version = json.loads((src / 'manifest.json').read_text())['version']
                    self.assertEqual((state / 'helper-version').read_text().strip(), version)
                    self.assertIn('=== "' + version + '"', (src / 'BarWidget.qml').read_text())
                    self.assertEqual(json.loads((state / 'status.json').read_bytes())['code'], 'ready')
                    install.main(['--remove'])
                    self.assertTrue((state / 'status.json').is_file())
                    self.assertFalse(binary.exists())
                    self.assertFalse((state / 'helper-version').exists())
                    self.assertEqual(menu.read_text(), original)
                    self.assertEqual(before, snapshot())
            finally:
                os.umask(previous_mask)
