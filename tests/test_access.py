"""No real credentials or desktop bus. Exercise failure paths and secret transport."""
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from vaultsync import Problem, access
from vaultsync.keyring import KEY, KeyringSession, keyring_session, libraries


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = secrets.token_urlsafe(32).encode()

    def test_rclone_only_receives_one_anonymous_pipe(self):
        original = subprocess.run
        def inspect(cmd, **kw):
            for arg in cmd:
                self.assertFalse(self.key in os.fsencode(arg))
            self.assertFalse(any(k.startswith(('RCLONE_', '_RCLONE_')) for k in kw['env']))
            self.assertFalse(any(self.key in os.fsencode(v) for v in kw['env'].values()))
            fd, = kw['pass_fds']
            self.assertTrue(os.readlink('/proc/self/fd/' + str(fd)).startswith('pipe:['))
            command = cmd[cmd.index('--password-command') + 1]
            self.assertEqual(command, f'/usr/bin/cat /proc/self/fd/{fd}')
            self.assertFalse(os.get_inheritable(fd))
            actual = original(command.split(), capture_output=True, pass_fds=(fd,), check=True)
            self.assertTrue(actual.stdout == self.key)
            self.assertFalse(os.read(fd, 1))
            self.assertEqual(kw['input'], b'payload')
            self.assertIn('--ask-password=false', cmd)
            self.fd = fd
            return subprocess.CompletedProcess(cmd, 0)
        with (patch.object(KeyringSession, 'read', side_effect=lambda _: bytearray(self.key)),
              patch('vaultsync.access.subprocess.run', side_effect=inspect),
              patch.dict(os.environ, {'RCLONE_CONFIG_PASS': 'ignored', '_RCLONE_CONFIG_KEY_FILE': 'ignored'})):
            access.run_rclone(self.root / 'config', ['rcat'], data=b'payload')
        with self.assertRaises(OSError):
            os.fstat(self.fd)
        self.assertFalse(list(self.root.iterdir()))

    def test_lazy_reuse_wipe_and_reacquire(self):
        with patch.object(KeyringSession, 'read', side_effect=lambda _: bytearray(self.key)) as load:
            with keyring_session() as outer:
                load.assert_not_called()
                buf = outer.password()
                with keyring_session() as inner:
                    self.assertIs(inner.password(), buf)
                load.assert_called_once_with(KEY)
            self.assertFalse(any(buf))
            with keyring_session() as new:
                self.assertIsNot(new, outer)
                self.assertTrue(new.password() == self.key)
            self.assertEqual(load.call_count, 2)

    def test_no_key_creation_on_lookup_failure_or_existing_accounts(self):
        account = self.root / 'rclone.conf'
        account.touch()
        with (patch.multiple(access, CONFIG=self.root, ACCOUNT=account),
              patch.object(KeyringSession, 'create') as create,
              patch.object(KeyringSession, 'read') as read,
              patch.object(access, 'run_rclone') as run):
            for code in ('keyring_unavailable', 'keyring_locked', 'keyring_missing', 'keyring_ambiguous'):
                read.side_effect = Problem(code)
                with self.assertRaisesRegex(Problem, code):
                    access.authorize(self.root / 'new.conf')
            account.unlink()
            read.side_effect = Problem('keyring_unavailable')
            with self.assertRaisesRegex(Problem, 'keyring_unavailable'):
                access.authorize(account)
            run.assert_not_called()
            create.assert_not_called()

    def test_search_without_unlock_or_bulk_secret_loading(self):
        _, _, Secret = libraries()
        for mode in ('locked', 'missing', 'ambiguous'):
            item = Mock()
            item.get_locked.return_value = True
            with keyring_session() as session:
                service = session.service = Mock()
                service.search_sync.return_value = {'locked': [item], 'missing': [],
                                                     'ambiguous': [item, item]}[mode]
                with self.assertRaisesRegex(Problem, 'keyring_' + mode):
                    session.password()
                self.assertEqual(service.search_sync.call_args.args[:3], (None, KEY, Secret.SearchFlags.ALL))
                service.unlock_sync.assert_not_called()
                item.load_secret_sync.assert_not_called()

    def test_lock_race_between_search_and_read(self):
        _, GLib, Secret = libraries()
        item = Mock()
        item.get_locked.return_value = False
        item.load_secret_sync.side_effect = GLib.Error.new_literal(
            Secret.error_get_quark(), 'synthetic', Secret.Error.IS_LOCKED)
        with keyring_session() as session:
            session.service = Mock()
            session.service.search_sync.return_value = [item]
            for _ in range(2):
                with self.assertRaisesRegex(Problem, 'keyring_locked'):
                    session.password()
            item.load_secret_sync.assert_called_once()
            session.service.unlock_sync.assert_not_called()

    def test_pipe_is_closed_after_timeout_and_exceptions(self):
        with patch.object(KeyringSession, 'read', side_effect=lambda _: bytearray(self.key)):
            for exception in (subprocess.TimeoutExpired('rclone', 1), OSError()):
                with patch.object(subprocess, 'run', side_effect=exception) as run:
                    with self.assertRaises((OSError, Problem)):
                        access.run_rclone('config', ['lsjson'])
                    fd, = run.call_args.kwargs['pass_fds']
                    with self.assertRaises(OSError):
                        os.fstat(fd)
