import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from vaultsync import cli
from vaultsync.access import Problem
from vaultsync.disk import remote_path
from vaultsync.files import atomic, digest, exclusive, read_json, read_vault, validate, write_json
from vaultsync.keyring import keyring_session
from vaultsync.sync import Sync, editor_open
from vaultsync.trial import keepass


class MemoryDisk:
    remote = 'Тест с пробелом/Учебная база.kdbx'

    def __init__(self, data):
        self.data = data
        self.count = 0
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.data if self.data is None else validate(self.data)

    def write(self, data, *, expected, archive):
        if self.data != expected:
            raise Problem('changed')
        self.count += 1
        self.data = data
        return self.read()


class Suite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'test.kdbx'
            password = secrets.token_urlsafe(20).encode()
            keepass(password, 'db-create', '-q', '-p', '-t', '100', path, repeat=2)
            cls.a = path.read_bytes()
            keepass(password, 'add', '-q', '-g', path, 'one')
            cls.b = path.read_bytes()
            keepass(password, 'add', '-q', '-g', path, 'two')
            cls.c = path.read_bytes()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / 'Новая база.kdbx'
        self.disk = MemoryDisk(self.a)
        self.messages = []
        self.open = False
        self.engine = self.restart()

    def restart(self):
        return Sync(self.dir / 'state', self.file, self.disk, opened=lambda: self.open,
                    notify=self.messages.append)

    def start(self):
        self.assertEqual(self.engine.run('init'), 'ok')
        self.assertEqual(self.file.read_bytes(), self.a)
        self.assertEqual(self.disk.count, 0)

    def test_new(self):
        self.start()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        st = self.file.stat()
        self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(st.st_ino, self.file.stat().st_ino)
        self.assertEqual(self.disk.count, 0)

    def test_no_source(self):
        self.disk.data = None
        self.assertEqual(self.engine.run('init'), 'missing')
        self.assertFalse(self.file.exists())

    def test_trial_can_finish_setup_after_access_loss_during_readback(self):
        profile = self.dir / 'profile.json'
        write_json(profile, dict(trial='a' * 16))
        with (patch.multiple(cli, PROFILE=profile, ACCOUNT=profile, CONFIG=self.dir,
                             STATE=self.engine.root, STATUS=self.engine.status),
              patch.object(cli, 'trial_binding'), patch.object(cli, 'load_trial', return_value=self.engine),
              patch.object(cli, 'control') as control, patch.object(cli, 'create_trial') as create):
            with patch.object(self.disk, 'read', side_effect=[self.a, self.a, Problem('keyring_unavailable')]):
                self.assertEqual(cli.setup(), 'keyring_unavailable')
            self.assertEqual(read_vault(self.file), self.a)
            self.assertFalse(self.engine.history.exists())
            control.assert_not_called()
            self.assertEqual(cli.status()['code'], 'ready')
            self.assertEqual(cli.setup(), 'ok')
            control.assert_called_once_with('enable', '--now', *cli.UNITS)
            create.assert_not_called()
            self.assertFalse(self.engine.retry.path.exists())
            self.assertEqual(self.disk.count, 0)

    def test_keyring_lost_during_final_editor_check(self):
        self.start()
        self.disk.data = self.b
        previous = read_json(self.engine.history)

        def editor_check():
            if self.engine.opened.call_count == 2:
                with keyring_session() as keys:
                    keys._invalidate()
            return False

        with patch.object(self.engine, 'opened', side_effect=editor_check):
            self.assertEqual(self.engine.run(), 'keyring_unavailable')
        self.assertEqual(read_vault(self.file), self.a)
        self.assertEqual(read_json(self.engine.history), previous)
        self.assertFalse(list(self.dir.glob('.staged-*')))

    def test_first_diverged(self):
        atomic(self.file, self.b)
        self.assertEqual(self.engine.run('init'), 'conflict')
        self.assertEqual(self.disk.count, 0)
        self.assertEqual(self.file.read_bytes(), self.b)

    def test_content_only(self):
        self.start()
        st = self.file.stat()
        os.utime(self.file, (888, 888))
        self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(self.disk.count, 0)
        variant = self.a[:-1] + bytes([self.a[-1] ^ 1])
        atomic(self.file, variant)
        os.utime(self.file, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(self.disk.data, variant)
        self.disk.data = self.b
        self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(self.file.read_bytes(), self.b)
        self.assertEqual(self.disk.count, 1)

    def test_pause_and_closed(self):
        self.start()
        self.open = True
        self.assertEqual(self.engine.run('pause'), 'paused')
        self.disk.data = self.b
        self.assertEqual(self.restart().run(), 'paused')
        self.assertEqual(self.engine.run('resume'), 'waiting')
        self.assertEqual(self.engine.archive.pending.read_bytes(), self.b)
        self.assertEqual(self.file.read_bytes(), self.a)
        self.disk.data = self.c
        self.open = False
        self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(self.file.read_bytes(), self.c)
        self.assertFalse(self.engine.archive.pending.exists())

    def test_editor_unknown(self):
        with patch('subprocess.run', side_effect=OSError):
            self.assertTrue(editor_open())

    def test_reopened(self):
        self.start()
        self.disk.data = self.b
        states = iter([False, True, True])
        self.engine.opened = lambda: next(states)
        self.assertEqual(self.engine.run(), 'waiting')
        self.assertEqual(self.file.read_bytes(), self.a)

    def test_closed_after_edit(self):
        self.start()
        self.open = True
        self.disk.data = self.c
        self.assertEqual(self.engine.run(), 'waiting')
        atomic(self.file, self.b)
        self.open = False
        self.assertEqual(self.restart().run(), 'conflict')
        self.assertEqual(self.file.read_bytes(), self.b)

    def conflict(self):
        self.start()
        self.disk.data = self.b
        atomic(self.file, self.c)
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.restart().run('resume'), 'conflict')
        self.assertEqual(self.messages, ['conflict'])
        folder = self.engine.root / 'conflicts' / self.engine.h.pair
        self.assertEqual(read_vault(folder / 'local.kdbx'), self.c)
        self.assertEqual(read_vault(folder / 'disk.kdbx'), self.b)
        return folder

    def test_merge(self):
        self.conflict()
        self.assertEqual(self.engine.run('merge'), 'no_merge')
        atomic(self.file, self.a)
        self.assertEqual(self.engine.run('merge'), 'ok')
        self.assertEqual(self.disk.data, self.a)
        self.assertEqual(self.disk.count, 1)

    def test_conflict_again(self):
        self.conflict()
        atomic(self.file, self.a)
        self.disk.data = self.c
        self.assertEqual(self.engine.run('merge'), 'conflict')
        self.assertEqual(len(list((self.engine.root / 'conflicts').glob('*/*.kdbx'))), 4)
        self.assertEqual(self.disk.data, self.c)
        self.assertEqual(self.disk.count, 0)

    def test_missing_local(self):
        self.start()
        self.file.unlink()
        self.assertEqual(self.engine.run(), 'missing')
        self.assertEqual(self.restart().run('init'), 'missing')
        self.assertFalse(self.file.exists())
        self.assertEqual(self.disk.data, self.a)

    def test_missing_remote(self):
        self.start()
        self.disk.data = None
        self.assertEqual(self.engine.run(), 'missing')
        self.assertEqual(self.file.read_bytes(), self.a)
        self.disk.data = self.b
        self.assertEqual(self.engine.run(), 'missing')
        self.assertEqual(self.engine.run('resume'), 'conflict')

    def test_lost_state(self):
        self.start()
        self.engine.history.unlink()
        self.disk.data = self.b
        self.assertEqual(self.engine.run(), 'conflict')
        self.engine.history.write_text('{}')
        self.assertEqual(self.engine.run(), 'unsafe')
        self.assertEqual(self.file.read_bytes(), self.a)

    def test_equal_independent_edits(self):
        self.start()
        self.disk.data = self.b
        atomic(self.file, self.b)
        self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(self.disk.count, 0)

    def test_bad_paths(self):
        for name in ['/a.kdbx', 'bad\n.kdbx', 'test:x.kdbx', '../x.kdbx', 'x.key',
                     'a//b.kdbx', 'a/./b.kdbx', 'a/ b.kdbx', 'x.kdbx/']:
            with self.assertRaises(Problem):
                remote_path(name)
        self.start()
        target = self.file.rename(self.dir / 'secret.key')
        self.file.symlink_to(target)
        self.assertEqual(self.engine.run(), 'unsafe')
        self.file.unlink()
        self.file.mkdir()
        self.assertEqual(self.engine.run(), 'unsafe')
        self.assertEqual(self.disk.count, 0)

    def test_corrupt_or_short(self):
        self.start()
        for bad in (b'', b'invalid'*200, self.a[:180], self.a[:-1]):
            self.disk.data = bad
            self.assertEqual(self.engine.run(), 'invalid')
            self.assertEqual(self.file.read_bytes(), self.a)

    def test_backup_error(self):
        self.start()
        self.disk.data = self.b
        with patch.object(self.engine.archive, 'snapshot', side_effect=OSError):
            self.assertEqual(self.engine.run(), 'io')
        self.assertEqual(self.file.read_bytes(), self.a)

    def test_retention_restore(self):
        folder = self.conflict()
        for _ in range(14):
            self.engine.archive.snapshot(self.a)
        backups = list((self.engine.root / 'backups').glob('*.kdbx'))
        self.assertEqual(len(backups), 10)
        self.assertTrue((folder / 'disk.kdbx').exists())
        restored = self.dir / 'restored.kdbx'
        self.engine.archive.restore(backups[0], restored)
        self.assertEqual(restored.read_bytes(), self.a)
        with self.assertRaises(Problem):
            self.engine.archive.restore(backups[0], restored)

    def test_uncertain_upload(self):
        self.start()
        atomic(self.file, self.b)
        original = self.disk.write

        def lost_reply(data, **options):
            original(data, **options)
            raise Problem('offline')

        with patch.object(self.disk, 'write', side_effect=lost_reply):
            self.assertEqual(self.engine.run(), 'offline')
            self.assertEqual(read_json(self.engine.history)['base'], digest(self.a))
        self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(self.disk.count, 1)

    def test_keyring_loss_and_another_save_during_upload(self):
        self.start()
        atomic(self.file, self.b)
        original = self.disk.write

        def save_again(data, **options):
            observed = original(data, **options)
            atomic(self.file, self.c)
            with keyring_session() as keys:
                keys._invalidate()
            return observed

        with patch.object(self.disk, 'write', side_effect=save_again):
            self.assertEqual(self.engine.run(), 'keyring_unavailable')
        self.assertEqual(read_json(self.engine.history)['base'], digest(self.a))
        self.engine.request_retry()
        self.assertEqual(self.restart().run(), 'conflict')
        self.assertEqual(self.disk.count, 1)
        self.assertEqual(read_vault(self.file), self.c)
        self.assertEqual(self.disk.data, self.b)

    def test_network_before_upload(self):
        self.start()
        atomic(self.file, self.b)
        with patch.object(self.disk, 'write', side_effect=Problem('offline')):
            self.assertEqual(self.engine.run(), 'offline')
        self.disk.data = self.c
        self.assertEqual(self.restart().run(), 'conflict')
        self.assertEqual(self.disk.count, 0)

    def test_changed_before_write(self):
        self.start()
        atomic(self.file, self.b)
        with patch.object(self.disk, 'read', side_effect=[self.a, self.c, self.c]):
            self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.disk.count, 0)

    def test_newer_cloud_after_upload(self):
        self.start()
        atomic(self.file, self.b)
        with patch.object(self.disk, 'read', side_effect=[self.a, self.a, self.c]):
            self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.restart().run(), 'conflict')
        self.assertEqual(self.disk.count, 1)
        self.assertEqual(self.file.read_bytes(), self.b)
        self.assertEqual(read_vault(self.engine.root / 'conflicts' / self.engine.h.pair / 'disk.kdbx'), self.c)

    def test_merge_preflight_race(self):
        previous = self.conflict()
        atomic(self.file, self.a)
        with patch.object(self.disk, 'read', side_effect=[self.b, self.c]):
            self.assertEqual(self.engine.run('merge'), 'conflict')
        self.assertEqual(self.disk.count, 0)
        self.assertTrue(previous.exists())
        self.assertEqual(read_vault(self.engine.root / 'conflicts' / self.engine.h.pair / 'disk.kdbx'), self.c)

    def test_disk_blocked_after_check(self):
        self.start()
        atomic(self.file, self.b)
        with patch.object(self.disk, 'write', side_effect=Problem('contended')) as write:
            self.assertEqual(self.engine.run(), 'contended')
            write.assert_called_once()
        self.assertEqual(self.disk.data, self.a)
        self.disk.data = self.c
        self.assertEqual(self.restart().run(), 'conflict')

    def test_fsync_failure_before_replace(self):
        self.start()
        self.disk.data = self.b
        original = atomic

        def interrupted(path, data, **kwargs):
            if path == self.file:
                with patch('os.fsync', side_effect=OSError('disk full')):
                    original(path, data, **kwargs)
            else:
                original(path, data, **kwargs)

        with patch('vaultsync.sync.atomic', side_effect=interrupted):
            self.assertEqual(self.engine.run(), 'io')
        self.assertEqual(read_vault(self.file), self.a)
        self.assertFalse(list(self.dir.glob('.staged-*')))
        self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(read_vault(self.file), self.b)

    def test_changed_during_write(self):
        self.start()
        atomic(self.file, self.b)
        original = self.disk.write

        def save(data, **options):
            result = original(data, **options)
            atomic(self.file, self.c)
            return result

        with patch.object(self.disk, 'write', side_effect=save):
            self.assertEqual(self.engine.run(), 'ok')
        self.assertEqual(self.disk.data, self.c)
        self.assertEqual(self.disk.count, 2)

    def test_crash_before_record(self):
        self.start()
        self.disk.data = self.b
        with patch.object(self.engine, 'common', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.engine.run()
        self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(self.disk.count, 0)

    def test_exclusive(self):
        with exclusive(self.engine.root):
            with self.assertRaisesRegex(Problem, 'busy'):
                self.restart().run()
        self.assertEqual(self.disk.reads, 0)

    def test_status_private(self):
        self.conflict()
        value = self.engine.status.read_text()
        self.assertEqual(set(json.loads(value)), {'code', 'last', 'conflict', 'paused', 'missing'})
        for secret in [str(self.file), digest(self.a), self.disk.remote]:
            self.assertNotIn(secret, value)
