"""Settings switch tests use disposable user folders, never the real account."""
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from vaultsync import profiles, settings
from vaultsync.access import Problem, private
from vaultsync.disk import Disk
from vaultsync.files import atomic, read_json, read_vault, write_json
from vaultsync.trial import keepass


class SettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'seed.kdbx'
            password = secrets.token_hex(16).encode()
            keepass(password, 'db-create', '-p', '-t', '100', p, repeat=2)
            cls.a = p.read_bytes()
            keepass(password, 'add', '-g', p, 'other')
            cls.b = p.read_bytes()

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        # PrivateTmp deliberately excludes /tmp and /var/tmp in the service.
        home = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=os.getenv('XDG_RUNTIME_DIR') or Path.home())))
        self.home = home
        self.folder = home / 'Рабочая папка 10% "тест"'
        self.folder.mkdir(mode=0o755)
        self.folder.chmod(0o755)
        self.path = self.folder / 'База.kdbx'
        config = private(home / 'config')
        state = private(home / 'state')
        self.profile = config / 'profile.json'
        self.shared = state
        self.config = config
        data = private(home / 'data')
        trial = 'a' * 16
        local = private(data / 'vault') / 'Demo.kdbx'
        atomic(local, self.a)
        self.original = dict(trial=trial, local=str(local),
                             remote='Omarchy-KeePassXC-test-' + trial + '/Учебная база.kdbx')
        write_json(self.profile, self.original)
        keys = dict(CONFIG=config, STATE=state, HOME=home, PROFILE=self.profile, TRIAL=config/'trial.json')
        stack.enter_context(patch.multiple(profiles, **keys, DATA=data, ACCOUNT=config / 'rclone.conf',
                                           ACCOUNTS=config/'accounts', NAMES=config/'names.json'))
        stack.enter_context(patch.multiple(settings, **keys, WATCH=home/'path.d/50.conf',
                                           WRITABLE=home/'service.d/50.conf'))
        self.control = stack.enter_context(patch.object(settings, 'control'))
        self.read = stack.enter_context(patch.object(Disk, 'read', return_value=self.a))
        self.upload = stack.enter_context(patch.object(Disk, 'write', side_effect=AssertionError('upload during setup')))
        stack.enter_context(patch('vaultsync.sync.Sync.__init__', self.make_init()))
        self.req = dict(account='default', folder=str(self.folder), remote='Общая/База.kdbx')

    @staticmethod
    def make_init():
        from vaultsync.sync import Sync
        original = Sync.__init__
        def init(engine, *args, **kwargs):
            original(engine, *args, **kwargs, opened=lambda: False)
        return init

    def check(self, **changes):
        return settings.handle({**self.req, **changes, 'op': 'check'})

    def apply(self, preview, **changes):
        return settings.handle({**self.req, **changes, 'op': 'apply', 'signature': preview['signature']})

    def test_read_only_before_enable_and_return_to_trial(self):
        old = profiles.engine_for(profiles.current())
        review = self.check()
        self.assertEqual(review['result'], 'download')
        self.assertFalse(self.path.exists())
        self.assertEqual(profiles.current(), self.original)
        self.assertFalse(self.control.called)
        self.assertEqual(self.apply(review)['code'], 'ok')
        self.assertEqual(read_vault(self.path), self.a)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o755)
        self.assertIn('10%%', settings.WATCH.read_text())
        self.assertIn('\\"тест\\"', settings.WRITABLE.read_text())
        self.assertFalse(read_json(self.shared/'status.json')['demo'])
        with self.assertRaisesRegex(Problem, 'changed'):
            old.run()
        self.apply(self.check(trial=True), trial=True)
        self.assertEqual(profiles.current(), self.original)
        self.assertTrue(read_json(self.shared/'status.json')['demo'])
        self.assertFalse(settings.WATCH.exists())
        self.assertFalse(settings.WRITABLE.exists())
        self.assertEqual(read_vault(self.path), self.a)
        self.upload.assert_not_called()

    def test_matching_local_not_replaced(self):
        atomic(self.path, self.a, vault=True)
        st = self.path.stat()
        review = self.check()
        self.assertEqual(review['result'], 'match')
        self.apply(review)
        self.assertEqual(st.st_ino, self.path.stat().st_ino)
        self.assertFalse(self.upload.called)
        self.assertEqual(profiles.engine_for(profiles.current()).run(), 'ok')

    def test_existing_local_diverges(self):
        atomic(self.path, self.b, vault=True)
        review = self.check()
        self.assertEqual(review['result'], 'diverged')
        self.assertEqual(self.apply(review)['code'], 'conflict')
        self.assertEqual(read_vault(self.path), self.b)
        engine = profiles.engine_for(profiles.current())
        self.assertEqual(engine.run('resume'), 'conflict')
        pair = engine.root / 'conflicts' / engine.h.pair
        self.assertEqual(read_vault(pair / 'local.kdbx'), self.b)
        self.assertEqual(read_vault(pair / 'disk.kdbx'), self.a)

    def test_cloud_changed_during_review(self):
        review = self.check()
        self.read.return_value = self.b
        with self.assertRaisesRegex(Problem, 'changed'):
            self.apply(review)
        self.assertEqual(profiles.current(), self.original)
        self.assertFalse(self.path.exists())

    def test_local_appeared_during_review(self):
        review = self.check()
        atomic(self.path, self.b, vault=True)
        with self.assertRaisesRegex(Problem, 'changed'):
            self.apply(review)
        self.assertEqual(read_vault(self.path), self.b)

    def test_missing_cloud_file(self):
        self.read.return_value = None
        with self.assertRaisesRegex(Problem, 'missing'):
            self.check()
        self.assertEqual(profiles.current(), self.original)

    def test_unfinished_upload_blocks_switching_profiles(self):
        old = profiles.engine_for(profiles.current())
        write_json(old.archive.upload, {})
        with self.assertRaisesRegex(Problem, 'contended'):
            self.check()
        self.assertEqual(profiles.current(), self.original)
        self.assertFalse(self.read.called)
        self.assertFalse(self.control.called)

    def test_detached_local_folder_stops_sync(self):
        self.apply(self.check())
        self.folder.rename(self.home / 'offline')
        engine = profiles.engine_for(profiles.current())
        self.assertEqual(engine.run(), 'missing')
        self.assertFalse(self.folder.exists())
        self.assertTrue((engine.root / 'backups').is_dir())
        self.assertFalse(self.upload.called)

    def test_isolate_accounts(self):
        second = 'f' * 32
        review = self.check()
        with self.assertRaisesRegex(Problem, 'changed'):
            self.apply(review, account=second)
        self.apply(review)
        first = profiles.engine_for(profiles.current())
        self.apply(self.check(account=second), account=second)
        next_engine = profiles.engine_for(profiles.current())
        self.assertNotEqual(first.root, next_engine.root)
        self.assertNotEqual(first.disk.config, next_engine.disk.config)
        with self.assertRaisesRegex(Problem, 'changed'):
            first.run()

    def test_systemd_failure_restores_active_profile(self):
        self.control.side_effect = [subprocess.CalledProcessError(1, ['systemctl']), None, None, None]
        with self.assertRaises(subprocess.CalledProcessError):
            self.apply(self.check())
        self.assertEqual(profiles.current(), self.original)
        self.assertFalse(settings.WATCH.exists())
        self.assertEqual(read_vault(self.path), self.a)

    def test_unsafe_paths_and_ids(self):
        (self.home / 'link').symlink_to(self.folder)
        for bad in [dict(folder=str(self.home/'link')), dict(folder='/'), dict(folder=str(self.home)),
                    dict(remote='../foo.kdbx'), dict(remote='A\nPathChanged=/tmp/v.kdbx'),
                    dict(account='../other'), dict(remote='private.txt')]:
            with self.assertRaises(Problem):
                self.check(**bad)
        self.assertFalse(self.read.called)

    def test_add_and_rename_accounts(self):
        with patch.object(profiles, 'authorize', side_effect=lambda path: atomic(path, b"test")), \
                patch.object(profiles, 'check_config'):
            first = settings.handle(dict(op='add', label='Личный'))
            second = settings.handle(dict(op='add', label='Второй'))
            self.assertNotEqual(first['account'], second['account'])
            self.assertEqual(len(second['accounts']), 2)
            with self.assertRaisesRegex(Problem, 'bad_name'):
                settings.handle(dict(op='rename', label='Личный', account=second['account']))
            renamed = settings.handle(dict(op='rename', label='Изменено', account=first['account']))
            self.assertEqual(renamed['accounts'][0]['name'], 'Изменено')
            self.assertEqual(profiles.current(), self.original)

    def test_browser_rejects_control_names(self):
        raw = b'[{"Name":"<img>.KDBX","IsDir":false},{"Name":"dir","IsDir":true},' \
              b'{"Name":"bad\\n.kdbx"},{"Name":"../secret.kdbx"},{"Name":"s.key"}]'
        with patch.object(Disk, 'run', return_value=raw):
            items = profiles.browse('default', '')['items']
        self.assertEqual([obj['name'] for obj in items], ['dir', '<img>.KDBX'])
        # Every user-provided path is plain text. Omarchy Button uses PlainText.
        ui = (Path(__file__).resolve().parents[1] / 'VaultSettings.qml').read_text()
        self.assertIn('textFormat: Text.PlainText', ui)
        self.assertNotIn('Qt.openUrlExternally', ui)
