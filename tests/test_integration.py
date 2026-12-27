"""Local-only integration tests. No contact with the real Disk or keyring."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import install
from vaultsync.access import Problem, check_config, run_rclone
from vaultsync.disk import Disk
from vaultsync.files import atomic, read_vault
from vaultsync.sync import Sync, editor_open
from vaultsync.trial import keepass


class Integrations(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.password = secrets.token_urlsafe(28).encode()
        self.local = self.root / 'Demo.kdbx'
        keepass(self.password, 'db-create', '-q', '-p', '-t', '100', self.local, repeat=2)
        self.local.chmod(0o600)

    def test_real_cli_encrypted_rclone(self):
        base = self.root / 'Диск'
        base.mkdir(mode=0o700)
        control = base / 'control.key'
        control.write_bytes(secrets.token_bytes(48))
        before = control.read_bytes()
        cloud = base / 'Учебная база.kdbx'
        atomic(cloud, read_vault(self.local))
        config = self.root / 'profile.conf'
        config.touch(mode=0o600)
        key = secrets.token_urlsafe(32).encode()
        lookup = self.enterContext(patch('vaultsync.keyring.KeyringSession.read',
                                         side_effect=lambda attrs: bytearray(key)))
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.root)
        for cmd in (['config', 'encryption', 'set'],
                    ['config', 'create', 'ya', 'local', '--no-output']):
            self.assertEqual(run_rclone(config, cmd).returncode, 0)
        check_config(config)
        self.assertNotIn(b'type = local', config.read_bytes())
        disk = Disk('Диск/Учебная база.kdbx', config)
        # The real plugin refuses non-Yandex backends. Use local only for this fixture.
        self.assertRaisesRegex(Problem, 'unsafe', disk.require_yandex)
        disk.require_yandex = lambda: None
        sync = Sync(self.root / 'state', self.local, disk, opened=lambda: False)
        self.assertEqual(sync.run('init'), 'ok')
        keepass(self.password, 'add', '-q', '-g', self.local, 'alpha')
        lookup.reset_mock()
        with patch.dict(os.environ, {'RCLONE_DRY_RUN': 'true', 'RCLONE_CONFIG_YA_TYPE': 'invalid',
                                     '_RCLONE_CONFIG_KEY_FILE': str(control)}):
            self.assertEqual(sync.run(), 'ok')
        lookup.assert_called_once()
        self.assertEqual(cloud.read_bytes(), self.local.read_bytes())
        keepass(self.password, 'add', '-q', '-g', cloud, 'beta')
        self.assertEqual(sync.run(), 'ok')
        self.assertIn(b'beta', keepass(self.password, 'ls', '-q', self.local))
        keepass(self.password, 'add', '-q', '-g', self.local, 'left')
        keepass(self.password, 'add', '-q', '-g', cloud, 'right')
        self.assertEqual(sync.run(), 'conflict')
        pair = sync.root / 'conflicts' / sync.h.pair
        keepass(self.password, 'merge', '-s', '-q', self.local, pair / 'disk.kdbx')
        self.assertEqual(sync.run('merge'), 'ok')
        entries = keepass(self.password, 'ls', '-q', cloud).splitlines()
        self.assertTrue({b'alpha', b'beta', b'left', b'right'} <= set(entries))
        self.assertEqual(control.read_bytes(), before)
        self.assertEqual(sorted(base.iterdir()), sorted([control, cloud]))
        self.assertEqual(sync.run('pause'), 'paused')
        restored = self.root / 'Restored.kdbx'
        sync.archive.restore(pair / 'local.kdbx', restored)
        self.assertIn(b'left', keepass(self.password, 'ls', '-q', restored))
        self.assertEqual(sync.run('resume'), 'ok')
        key = secrets.token_urlsafe(32).encode()
        previous = cloud.read_bytes()
        self.assertEqual(sync.run(), 'config_error')
        self.assertEqual(cloud.read_bytes(), previous)
        self.assertFalse(key in sync.status.read_bytes())

    def test_running_keepassxc(self):
        # A private bus and test-only config avoid sending anything to the user's instance.
        env = dict(os.environ, HOME=str(self.root), QT_QPA_PLATFORM='offscreen',
                   XDG_CONFIG_HOME=str(self.root), XDG_CACHE_HOME=str(self.root),
                   XDG_RUNTIME_DIR=str(self.root))
        cfg = self.root / 'demo.ini'
        cfg.write_text('[GUI]\nShowTrayIcon=true\nMinimizeToTray=true\n')
        proc = subprocess.Popen(['dbus-run-session', '--', '/usr/bin/keepassxc',
                                 '--config', cfg, '--localconfig', self.root / 'local.ini',
                                 '--minimized', '--pw-stdin', self.local],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        try:
            proc.stdin.write(self.password+b'\n')
            proc.stdin.close()
            for _ in range(40):
                if editor_open():
                    break
                time.sleep(.1)
            time.sleep(.5)
            self.assertIsNone(proc.poll())
            self.assertTrue(editor_open())
            remote = self.root / 'new.kdbx'
            initial = read_vault(self.local)
            atomic(remote, initial)
            class TestDisk:
                def read(self):
                    return read_vault(remote)
            disk = TestDisk()
            disk.remote = 'demo.kdbx'
            sync = Sync(self.root / 'state', self.local, disk)
            self.assertEqual(sync.run('init'), 'ok')
            keepass(self.password, 'add', '-q', '-g', remote, 'remote')
            self.assertEqual(sync.run(), 'waiting')
            self.assertEqual(read_vault(self.local), initial)
        finally:
            if proc.poll() is None:
                # Leave dbus-run-session alive to reap the test editor after
                # it has flushed local.ini. Never signal the desktop instance.
                subprocess.run(['pkill', '-TERM', '-g', str(proc.pid), '-x', 'keepassxc'],
                               capture_output=True)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 9)
                proc.wait()
                raise
        sync.opened = lambda: False
        self.assertEqual(sync.run(), 'ok')
        self.assertEqual(read_vault(self.local), read_vault(remote))

    def test_merge_same_entry_and_deletion(self):
        from tests.test_sync import MemoryDisk
        for title in ['one', 'two']:
            keepass(self.password, 'add', '-q', '-g', self.local, title)
        disk = MemoryDisk(read_vault(self.local))
        sync = Sync(self.root / 'state', self.local, disk, opened=lambda: False)
        self.assertEqual(sync.run('init'), 'ok')
        other = self.root / 'other.kdbx'
        atomic(other, disk.read())
        keepass(self.password, 'edit', '-q', '-u', 'left', self.local, 'one')
        time.sleep(1.05)  # Different KeePassXC modification times, even on KDBX 3.
        keepass(self.password, 'edit', '-q', '-u', 'right', other, 'one')
        keepass(self.password, 'rm', '-q', other, 'two')
        disk.data = read_vault(other)
        self.assertEqual(sync.run(), 'conflict')
        pair = sync.root / 'conflicts' / sync.h.pair
        saved = [read_vault(pair / filename) for filename in ['local.kdbx', 'disk.kdbx']]
        keepass(self.password, 'merge', '-q', '-s', self.local, pair / 'disk.kdbx')
        self.assertEqual(sync.run('merge'), 'ok')
        atomic(other, disk.read())
        self.assertEqual(keepass(self.password, 'show', '-q', '-a', 'UserName', other, 'one').strip(), b'right')
        self.assertNotIn(b'two', keepass(self.password, 'ls', '-q', other).splitlines())
        self.assertEqual(saved, [read_vault(pair / f) for f in ['local.kdbx', 'disk.kdbx']])
        self.assertIn(b'two', keepass(self.password, 'ls', '-q', pair / 'local.kdbx').splitlines())

    def test_locked_keyring(self):
        with (patch('vaultsync.disk.check_config'),
              patch('vaultsync.keyring.KeyringSession.read', side_effect=Problem('keyring_locked')),
              patch('vaultsync.access.subprocess.run') as rclone):
            with self.assertRaisesRegex(Problem, 'keyring_locked'):
                Disk('test.kdbx', self.local).read()
            rclone.assert_not_called()

    def test_http_auth_and_quota(self):
        for error, code in [(b'401 Unauthorized', 'auth'), (b'403 Forbidden', 'auth'),
                            (b'oauth2: invalid_grant', 'auth'), (b"couldn't fetch token", 'auth'),
                            (b'GET /download?token=540153: i/o timeout', 'offline'),
                            (b'ya:token-list/34032.kdbx: connection refused', 'offline'),
                            (b'507 quota', 'io'), (b'network unavailable', 'offline')]:
            response = subprocess.CompletedProcess([], 1, b'', error)
            with patch('vaultsync.disk.check_config'), patch('vaultsync.disk.run_rclone', return_value=response):
                with self.assertRaisesRegex(Problem, code):
                    Disk('test.kdbx', self.local).read()

    def test_menu_reversible(self):
        for src in ['{}', '{\n  // Example\n}', '{"vpn":{"action":"vpn"}}',
                    '{\n// Docs\n "vpn": {"action":"vpn"}\n}\n']:
            added = install.menu_text(src, False)
            self.assertEqual(install.menu_text(added, False), added)
            self.assertEqual(install.menu_text(added, True), src)
            if '//' not in src:
                self.assertIn('apps.' + install.NAME, json.loads(added))
                self.assertNotIn(install.NAME, json.loads(added))

    def test_catalogs_match(self):
        lang = Path(__file__).resolve().parents[1] / 'i18n'
        self.assertEqual(json.loads((lang / 'ru.json').read_bytes()).keys(),
                         json.loads((lang / 'en.json').read_bytes()).keys())
