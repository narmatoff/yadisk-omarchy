"""Run the real comparison with a synthetic vault and scripted rclone replies."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from vaultsync import Problem
from vaultsync.access import ENCRYPTED
from vaultsync.disk import Disk
from vaultsync.files import atomic, read_json
from vaultsync.keyring import KeyringSession, keyring_session
from vaultsync.network import NetworkError, REASONS, network_check
from vaultsync.sync import Sync
from vaultsync.trial import keepass


def reply(output=b'', error=b'', code=0):
    return subprocess.CompletedProcess([], code or int(bool(error)), output, error)


class NetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'demo.kdbx'
            keepass(secrets.token_hex(16).encode(), 'db-create', '-q', '-p', '-t', '100', path, repeat=2)
            cls.data = path.read_bytes()

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'account.conf'
        atomic(config, ENCRYPTED)
        self.disk = Disk('private/account.kdbx', config)
        self.messages = []
        self.sync = Sync(root / 'state', root / 'local.kdbx', self.disk,
                         opened=lambda: False, notify=self.messages.append)
        atomic(self.sync.local, self.data)
        self.meta = reply(json.dumps(dict(IsDir=False, Name='account.kdbx', Size=len(self.data))).encode())
        self.download = reply(self.data)
        self.log = self.enterContext(redirect_stderr(StringIO()))
        self.sleep = self.enterContext(patch('vaultsync.network.time.sleep'))
        self.lookup = self.enterContext(patch.object(
            KeyringSession, 'read', side_effect=lambda _: bytearray(b'secret-key')))
        self.run = self.enterContext(patch('vaultsync.access.subprocess.run'))

    def test_transient_download_is_quiet_and_reuses_the_session(self):
        def interrupted(cmd, **kwargs):
            fd, = kwargs['pass_fds']
            self.assertEqual(os.read(fd, 64), b'secret-key')
            self.assertIn('--low-level-retries=1', cmd)
            self.assertIn('--retries=1', cmd)
            if self.run.call_count == 1:
                self.assertIn('lsjson', cmd)
                return self.meta
            self.assertIn('cat', cmd)
            if self.run.call_count == 2:
                return reply(error=b'GET https://private/401/locked?token=secret: connection reset by peer')
            return self.download

        def waiting(seconds):
            self.assertEqual(read_json(self.sync.status)['code'], 'checking')
            self.assertEqual(self.messages, [])

        self.sleep.side_effect = waiting
        self.run.side_effect = interrupted
        self.assertEqual(self.sync.run(), 'ok')
        self.assertEqual(self.run.call_count, 3)
        self.lookup.assert_called_once()
        self.sleep.assert_called_once_with(3)
        self.assertEqual(self.messages, [])
        self.assertNotIn('network_reason', read_json(self.sync.status))
        self.assertEqual(self.log.getvalue().splitlines(), [
            'network operation=download reason=connection result=retry',
            'network operation=download reason=connection result=recovered'])

    def test_second_failure_warns_once_preserves_baseline_and_recovers_next_cycle(self):
        self.run.side_effect = [self.meta, self.download]
        self.assertEqual(self.sync.run(), 'ok')
        before = read_json(self.sync.history)
        error = reply(error=b'lookup private.example: no such host\nAuthorization: Bearer private')
        for _ in range(2):
            self.run.side_effect = [subprocess.TimeoutExpired(['private'], 85, stderr=b'secret'), error]
            self.assertEqual(self.sync.run(), 'offline')
            status = read_json(self.sync.status)
            self.assertEqual(status['network_reason'], 'dns')
            self.assertEqual(status['last'], before['last'])
            self.assertEqual(read_json(self.sync.history), before)
            self.assertEqual(self.sync.local.read_bytes(), self.data)
            self.assertFalse(self.sync.retry.path.exists())
            self.assertNotIn('private', json.dumps(status))
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual(self.messages, ['offline'])
        self.assertEqual(self.log.getvalue().splitlines(), [
            'network operation=metadata reason=timeout result=retry',
            'network operation=metadata reason=dns result=failed'] * 2)
        self.run.side_effect = [self.meta, self.download]
        self.assertEqual(self.sync.run(), 'ok')
        self.assertNotIn('network_reason', read_json(self.sync.status))

    def test_only_one_retry_across_metadata_and_download(self):
        self.run.side_effect = [reply(error=b'HTTP 503 Service Unavailable'), self.meta,
                                reply(error=b'context deadline exceeded')]
        self.assertEqual(self.sync.run(), 'offline')
        self.sleep.assert_called_once_with(3)
        self.assertEqual(read_json(self.sync.status)['network_reason'], 'timeout')
        self.assertEqual(self.log.getvalue().splitlines(), [
            'network operation=metadata reason=server result=retry',
            'network operation=metadata reason=server result=recovered',
            'network operation=download reason=timeout result=failed'])

    def test_access_lost_during_delay_stops_before_another_process(self):
        def lock(seconds):
            with keyring_session() as session:
                session._invalidate('keyring_locked')

        self.run.return_value = reply(error=b'lookup host: no such host')
        self.sleep.side_effect = lock
        self.assertEqual(self.sync.run(), 'keyring_locked')
        self.run.assert_called_once()
        self.lookup.assert_called_once()
        self.assertEqual(self.messages, ['keyring_locked'])
        self.assertIn('retry_at', read_json(self.sync.status))
        self.assertNotIn('network_reason', read_json(self.sync.status))
        self.assertIn('result=stopped', self.log.getvalue())

    def test_no_retry_of_mutations_unclassified_commands_or_settings(self):
        self.run.return_value = reply(error=b'HTTP 502 Bad Gateway')
        with network_check():
            for command in ('rcat', 'rc', 'deletefile', 'listremotes', 'secret-argument'):
                with self.subTest(command=command), self.assertRaisesRegex(NetworkError, '^offline$'):
                    self.disk.run([command])
        with self.assertRaises(NetworkError):
            self.disk.read()
        self.assertEqual(self.run.call_count, 6)
        self.sleep.assert_not_called()
        self.assertNotIn('secret', self.log.getvalue())

    def test_lost_upload_reply_and_failed_recovery_leave_the_journal(self):
        self.run.side_effect = [self.meta, self.download]
        self.assertEqual(self.sync.run(), 'ok')
        before = read_json(self.sync.history)
        edited = self.data[:-1] + bytes([self.data[-1] ^ 1])
        atomic(self.sync.local, edited)
        backend = reply(b'[{"name":"ya","type":"yandex"}]')
        absent = reply(error=b'not found', code=4)
        broken = reply(error=b'HTTP 408')
        self.run.reset_mock()
        self.run.side_effect = [self.meta, self.download, self.meta, self.download,
                                backend, absent, absent, broken, broken, broken]
        self.assertEqual(self.sync.run(), 'offline')
        self.assertEqual(sum('rcat' in call.args[0] for call in self.run.call_args_list), 1)
        self.assertTrue(self.sync.archive.upload.exists())
        self.assertEqual(read_json(self.sync.history), before)
        self.assertEqual(self.sync.local.read_bytes(), edited)
        self.assertEqual(self.log.getvalue().splitlines(), [
            'network operation=upload reason=timeout result=failed',
            'network operation=metadata reason=timeout result=retry',
            'network operation=metadata reason=timeout result=failed'])

    def test_permanent_or_unrecognized_errors_are_not_retried(self):
        with network_check():
            for message, code, reason in (
                    (b'401 Unauthorized', 'auth', None), (b'{"status":403}', 'auth', None),
                    (b'config password', 'config_error', None), (b'409', 'contended', None),
                    (b'423 Locked', 'contended', None), (b'507', 'io', None),
                    (b'429 Too Many Requests', 'offline', 'rate_limit'),
                    (b'x509: certificate expired', 'offline', 'tls'),
                    (b'private/account.kdbx: secret', 'offline', 'unknown')):
                with self.subTest(message=message), self.assertRaises(Problem) as caught:
                    self.run.return_value = reply(error=message)
                    self.disk.read()
                self.assertEqual(str(caught.exception), code)
                self.assertEqual(getattr(caught.exception, 'reason', None), reason)
            self.run.return_value = reply(error=b'not found', code=4)
            self.assertIsNone(self.disk.read())
        self.sleep.assert_not_called()
        self.assertNotIn('secret', self.log.getvalue())

    def test_widget_uses_only_translated_reason_labels(self):
        source = Path(__file__).resolve().parents[1]
        widget = (source / 'BarWidget.qml').read_text()
        for lang in ('ru', 'en'):
            strings = json.loads((source / 'i18n' / (lang + '.json')).read_text())
            for reason in REASONS:
                self.assertTrue(strings['network_' + reason])
                self.assertIn('"' + reason + '"', widget)
