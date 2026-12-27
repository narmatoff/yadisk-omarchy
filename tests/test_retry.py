"""Worker retries and user actions, with simulated time and no desktop access."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from vaultsync import ACCESS_ERRORS, Problem, cli
from vaultsync.files import read_json, write_json
from vaultsync.sync import Sync
from tests.test_sync import MemoryDisk


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.messages = []
        self.now = self.enterContext(patch('vaultsync.retry.time.time', return_value=1000))
        self.disk = MemoryDisk(None)
        self.failure = self.enterContext(patch.object(
            self.disk, 'read', side_effect=Problem('keyring_locked')))
        self.sync = self.restart()

    def restart(self):
        return Sync(self.root, self.root / 'Demo.kdbx', self.disk, notify=self.messages.append)

    def test_backoff_survives_worker_restarts_and_path_events(self):
        for i, delay in enumerate((60, 120, 300, 600, 900, 900), 1):
            self.assertEqual(self.restart().run(), 'keyring_locked')
            at = self.now.return_value + delay
            self.assertEqual(read_json(self.sync.retry.path),
                             dict(code='keyring_locked', attempts=min(i, 5), retry_at=at))
            self.assertEqual(self.sync.retry.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(read_json(self.sync.status)['retry_at'], at)
            self.assertEqual(self.failure.call_count, i)
            self.now.return_value = at - 1
            with patch('vaultsync.sync.keyring_session', side_effect=AssertionError('early retry')), \
                    patch('vaultsync.sync.write_json', side_effect=AssertionError('status churn')):
                self.assertEqual(self.restart().run(), 'keyring_locked')
            self.now.return_value = at
        self.assertEqual(self.messages, ['keyring_locked'])

    def test_all_access_errors_and_manual_worker(self):
        for code in ACCESS_ERRORS:
            with self.subTest(code=code):
                self.failure.side_effect = Problem(code)
                self.sync.request_retry()
                self.assertEqual(self.sync.run(), code)
                self.assertEqual(self.sync.retry.waiting()['code'], code)
        with (patch.object(cli, 'PROFILE', self.sync.status), patch.object(cli, 'current'),
              patch.object(cli, 'engine_for', return_value=self.sync),
              patch.object(cli, 'STATUS', self.sync.status),
              patch.object(cli, 'control', side_effect=lambda *a, **kw: self.restart().run()) as start):
            for action in ('sync', 'retry', 'open'):
                self.failure.reset_mock()
                with patch.object(cli, 'choose', return_value='cancel'):
                    self.assertEqual(cli.run(action), 1)
                start.assert_called_with('start', cli.ENGINE, timeout=390)
                self.failure.assert_called_once()
                self.assertTrue(self.sync.retry.waiting())
            self.failure.reset_mock()
            self.assertEqual(cli.run('worker'), 0)
            self.failure.assert_not_called()

    def test_pause_and_other_profiles(self):
        self.assertEqual(self.sync.run(), 'keyring_locked')
        self.assertEqual(self.sync.run('pause'), 'paused')
        self.assertEqual(self.restart().run(), 'paused')
        self.assertEqual(self.failure.call_count, 1)
        self.assertEqual(self.restart().run('resume'), 'keyring_locked')
        second = Sync(self.root / 'other', self.root / 'Other.kdbx', self.disk)
        self.assertEqual(second.run(), 'keyring_locked')
        self.assertEqual(self.failure.call_count, 3)
        self.assertNotEqual(second.retry.path, self.sync.retry.path)

    def test_unexpected_clock_and_bad_metadata_do_not_disable_sync(self):
        self.assertEqual(self.sync.run(), 'keyring_locked')
        for record in ({}, [], None, {'code': 'other', 'attempts': 3, 'retry_at': 1100},
                       {'code': 'auth', 'attempts': 2, 'retry_at': 99999999},
                       {'code': 'auth', 'attempts': True, 'retry_at': 1100}):
            write_json(self.sync.retry.path, record)
            self.assertIsNone(self.sync.retry.waiting())
        self.sync.retry.path.write_bytes(b'{}' + b' ' * 2048)
        self.assertIsNone(self.sync.retry.waiting())
        self.failure.side_effect = Problem('offline')
        self.assertEqual(self.sync.run(), 'offline')
        self.assertFalse(self.sync.retry.path.exists())

    def test_retry_metadata_still_requires_a_private_regular_file(self):
        self.sync.retry.path.symlink_to(self.root / 'elsewhere')
        with self.assertRaisesRegex(Problem, 'unsafe'):
            self.sync.retry.waiting()
        self.sync.retry.path.unlink()
        write_json(self.sync.retry.path, {})
        self.sync.retry.path.chmod(0o644)
        with self.assertRaisesRegex(Problem, 'unsafe'):
            self.sync.retry.waiting()

    def test_menu_and_widget_expose_access_recovery(self):
        source = Path(__file__).resolve().parents[1]
        widget = (source / 'BarWidget.qml').read_text()
        for lang in ('ru', 'en'):
            strings = json.loads((source / 'i18n' / (lang + '.json')).read_text())
            for code in ACCESS_ERRORS | {'retry', 'unlockHint', 'nextCheck'}:
                self.assertTrue(strings[code])
                self.assertIn('"' + code + '"', widget)
        with (patch.object(cli, 'status', return_value=dict(code='keyring_locked', last=0)),
              patch.object(cli, 'current', return_value={}), patch.object(cli, 'choose') as choose):
            cli.menu()
            self.assertEqual(choose.call_args.args[1][:2], ['retry', 'local'])
