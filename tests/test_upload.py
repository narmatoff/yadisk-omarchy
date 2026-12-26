"""Inject competing clients and process loss at the actual server move boundary."""
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from vaultsync.access import Problem
from vaultsync.disk import Disk
from vaultsync.files import atomic, digest, read_json, read_vault, validate, write_json
from vaultsync.sync import Sync
from vaultsync.trial import keepass


class Server(Disk):
    def __init__(self, seed):
        super().__init__('Demo folder/База.kdbx')
        self.files = {self.remote: seed}
        self.before_move = lambda source, dest: None
        self.after_move = lambda source, dest: None
        self.reject = False

    def require_yandex(self):
        pass

    def exists(self, path):
        return path in self.files

    def read(self, path=None):
        data = self.files.get(path or self.remote)
        return None if data is None else validate(data)

    def run(self, args, data=b'', **kwargs):
        if args[0] == 'rcat':
            name = args[1].removeprefix('ya:')
            assert name.endswith('.pending') and name not in self.files
            self.files[name] = data
        elif args[0] == 'rc':
            assert args[:5] == ['rc', '--loopback', 'operations/movefile', 'srcFs=ya:', 'dstFs=ya:']
            assert '--ignore-existing' in args and '--immutable' in args
            src, dst = (a.split('=', 1)[1] for a in args[5:7])
            self.before_move(src, dst)
            if dst in self.files:
                if self.reject:
                    raise Problem('contended')
                return   # --ignore-existing also exits zero on a skipped move
            if src not in self.files:
                raise Problem('changed')
            self.files[dst] = self.files.pop(src)
            self.after_move(src, dst)
        elif args[0] == 'deletefile':
            name = args[1].removeprefix('ya:')
            assert name.endswith(('.pending', '.previous')) and name != self.remote
            del self.files[name]
        else:
            raise AssertionError(args[0])


class UploadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            seed = Path(folder) / 'seed.kdbx'
            password = secrets.token_hex(16).encode()
            keepass(password, 'db-create', '-p', '-t', '100', seed, repeat=2)
            cls.a = seed.read_bytes()
            for name in ('b', 'c', 'd'):
                keepass(password, 'add', '-q', '-g', seed, name)
                setattr(cls, name, seed.read_bytes())

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.local = self.root / 'test.kdbx'
        self.server = Server(self.a)
        self.target = self.server.remote
        self.engine = self.restart()
        self.assertEqual(self.engine.run('init'), 'ok')
        atomic(self.local, self.b)

    def restart(self):
        return Sync(self.root / 'state', self.local, self.server, opened=lambda: False)

    def assert_pair(self, local, remote):
        pair = self.engine.root / 'conflicts' / self.engine.h.pair
        self.assertEqual(read_vault(pair / 'local.kdbx'), local)
        self.assertEqual(read_vault(pair / 'disk.kdbx'), remote)
        self.assertEqual(self.engine.h.base, digest(self.a))
        self.assertFalse(self.engine.archive.upload.exists())
        self.assertEqual(self.restart().run(), 'conflict')

    def edit_before_capture(self, src, dst):
        if src == self.target:
            self.server.files[src] = self.c

    def edit_before_publish(self, src, dst):
        if src.endswith('.pending'):
            self.server.files[dst] = self.c

    def test_winner_between_last_read_and_capture(self):
        self.server.before_move = self.edit_before_capture
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.b, self.c)

    def test_winner_between_capture_and_publish(self):
        self.server.before_move = self.edit_before_publish
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.b, self.c)

    def test_yandex_rejects_late_destination(self):
        self.server.reject = True
        self.test_winner_between_capture_and_publish()

    def test_race_during_manual_merge(self):
        self.server.files[self.target] = self.d
        self.assertEqual(self.engine.run(), 'conflict')
        original = self.engine.h.pair
        atomic(self.local, self.a)
        self.server.before_move = self.edit_before_capture
        self.assertEqual(self.engine.run('merge'), 'conflict')
        self.assertNotEqual(self.engine.h.pair, original)
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.a, self.c)

    def test_winner_during_rollback_preserves_three_edits(self):
        def intervene(src, dst):
            self.edit_before_capture(src, dst)
            if src.endswith('.previous'):
                self.server.files[dst] = self.d
        self.server.before_move = intervene
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.read(), self.d)
        self.assertIn(self.c, self.server.files.values())
        self.assert_pair(self.b, self.c)

    def test_capture_crash_restores_exact_displaced_bytes(self):
        self.server.before_move = self.edit_before_capture
        with patch.object(self.server, 'after_move', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.engine.run()
        self.assertNotIn(self.target, self.server.files)
        self.assertTrue(self.engine.archive.upload.exists())
        self.engine = self.restart()
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.b, self.c)

    def test_restart_after_publish_does_not_repeat_upload(self):
        def crash(src, dst):
            if dst == self.target:
                raise SystemExit
        self.server.after_move = crash
        with self.assertRaises(SystemExit):
            self.engine.run()
        self.assertEqual(read_json(self.engine.history)['base'], digest(self.a))
        with patch.object(self.server, 'stage', side_effect=AssertionError('repeated upload')):
            self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(self.server.files, {self.target: self.b})
        self.assertFalse(self.engine.archive.upload.exists())

    def test_restart_does_not_replace_new_writer(self):
        with patch.object(self.server, 'after_move', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.engine.run()
        self.server.files[self.target] = self.c
        self.engine = self.restart()
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.b, self.c)

    def test_no_mutation_with_forged_recovery_path(self):
        with patch.object(self.server, 'after_move', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.engine.run()
        journal = self.engine.archive.upload
        write_json(journal, dict(read_json(journal), token='../foreign'))
        before = self.server.files.copy()
        self.assertEqual(self.restart().run(), 'unsafe')
        self.assertEqual(self.server.files, before)

    def test_upload_verification_before_displacing_live_file(self):
        def wrong_data(path, content):
            self.server.files[path] = self.c
        with patch.object(self.server, 'stage', side_effect=wrong_data), \
                patch.object(self.server, 'move', side_effect=AssertionError('displaced original')):
            self.assertEqual(self.engine.run(), 'io')
        self.assertEqual(self.server.read(), self.a)
        self.assertIn(self.c, self.server.files.values())
        self.assertEqual(self.engine.h.base, digest(self.a))

    def test_failure_to_persist_journal_prevents_upload(self):
        with patch('vaultsync.upload.write_json', side_effect=OSError):
            self.assertEqual(self.engine.run(), 'io')
        self.assertEqual(self.server.files, {self.target: self.a})

    def test_interrupted_staging_cannot_block_recovery(self):
        def interrupt(path, data):
            self.server.files[path] = data[:20]
            raise SystemExit
        with patch.object(self.server, 'stage', side_effect=interrupt), self.assertRaises(SystemExit):
            self.engine.run()
        self.assertEqual(self.server.read(), self.a)
        self.assertEqual(self.restart().run(), 'ok')
        self.assertEqual(self.server.read(), self.b)
        self.assertIn(self.b[:20], self.server.files.values())
        self.assertFalse(self.engine.archive.upload.exists())

    def test_offline_when_restoring_is_retried(self):
        self.server.before_move = self.edit_before_capture
        move = self.server.move
        def unavailable(source, destination):
            if source.endswith('.previous'):
                raise Problem('offline')
            move(source, destination)
        with patch.object(self.server, 'move', side_effect=unavailable):
            self.assertEqual(self.engine.run(), 'offline')
        self.assertTrue(self.engine.archive.upload.exists())
        self.assertEqual(self.engine.h.base, digest(self.a))
        self.engine = self.restart()
        self.assertEqual(self.engine.run(), 'conflict')
        self.assertEqual(self.server.files, {self.target: self.c})
        self.assert_pair(self.b, self.c)
