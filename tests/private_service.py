"""Child of test_service only. All fixtures, including the daemon, are disposable."""
import os
from pathlib import Path
import resource
import secrets
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vaultsync import Problem
from vaultsync.access import check_config, run_rclone
from vaultsync.disk import Disk
from vaultsync.files import atomic, digest, read_json, read_vault
from vaultsync.keyring import BUS, DEMO_KEY, KEY, ROOT, SERVICE, keyring_session, libraries
from vaultsync.sync import Sync
from vaultsync.trial import keepass


class Service(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        self.home = Path.home()
        self.assertEqual(self.home, Path.cwd())
        self.assertEqual(self.home.parent, Path('/tmp'))
        self.assertEqual(os.environ['XDG_RUNTIME_DIR'], str(self.home))
        self.assertEqual(os.environ['XDG_DATA_HOME'], str(self.home / 'data'))
        self.assertEqual(os.environ['DBUS_SESSION_BUS_ADDRESS'].split(',')[0],
                         'unix:path=' + str(self.home / 'bus'))
        self.assertTrue((self.home / 'bus').is_socket())
        self.control = self.home / 'keyring'
        self.control.mkdir()
        self.master = secrets.token_hex(24).encode()
        self.key = secrets.token_urlsafe(48).encode()
        self.daemon = None
        self.addCleanup(self.stop)
        self.Gio, self.GLib, _ = libraries()
        self.bus = self.Gio.bus_get_sync(self.Gio.BusType.SESSION, None)
        self.calls = []
        self.destinations = []
        self.forbidden = []

        def observe(connection, message, incoming):
            # Only collect method names and interface names. Never record bodies.
            if not incoming and message.get_message_type() == self.Gio.DBusMessageType.METHOD_CALL:
                member = message.get_member()
                self.calls.append(member)
                if member in ('SearchItems', 'OpenSession', 'GetSecret'):
                    self.destinations.append(message.get_destination())
                if member in ('Unlock', 'Prompt'):
                    self.forbidden.append(member)
                if member in ('Get', 'GetAll') and message.get_body().unpack()[0].endswith('.Collection'):
                    self.forbidden.append('collection-property')
            return message

        self.addCleanup(self.bus.remove_filter, self.bus.add_filter(observe))
        self.addCleanup(self.check_no_prompts)

    def check_no_prompts(self):
        self.assertEqual(self.forbidden, [])

    def call(self, method, args, signature, dest='org.freedesktop.DBus'):
        return self.bus.call_sync(dest, ROOT if dest == BUS else '/org/freedesktop/DBus',
                                  SERVICE if dest == BUS else 'org.freedesktop.DBus',
                                  method, self.GLib.Variant(signature, args), None,
                                  self.Gio.DBusCallFlags.NO_AUTO_START, 2000, None).unpack()

    def wait_for(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            if time.monotonic() > deadline:
                self.fail('Private daemon state change not observed')
            time.sleep(.01)

    def running(self):
        return self.call('NameHasOwner', (BUS,), '(s)')[0]

    def start(self, locked=False):
        self.assertFalse(self.running())
        args = ['/usr/bin/gnome-keyring-daemon', '--foreground', '--components=secrets',
                '--control-directory', self.control]
        if not locked:
            args.append('--unlock')  # Test fixture only, simulates login on a private bus.
        self.daemon = subprocess.Popen(args, stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not locked:
            self.daemon.stdin.write(self.master)
        self.daemon.stdin.close()
        self.wait_for(self.running)
        owner, = self.call('GetConnectionUnixProcessID', (BUS,), '(s)')
        self.assertEqual(owner, self.daemon.pid)

    def stop(self):
        if self.daemon:
            self.daemon.kill()
            self.daemon.wait(timeout=3)
            self.daemon = None
            self.wait_for(lambda: not self.running())

    def provision(self):
        self.start()
        with keyring_session() as keys:
            keys.create(KEY, 'Test', self.key)
            with self.assertRaisesRegex(Problem, 'keyring_ambiguous'):
                keys.create(KEY, 'Other', self.key)
        self.calls.clear()

    def new_profile_trial_and_browse(self):
        from vaultsync import access, cli, profiles
        self.start()
        load = cli.load_trial

        def local_config(config, args, **options):
            if args == ['config', 'encryption', 'set']:
                return run_rclone(config, args)
            self.assertEqual(args, ['config', 'create', 'ya', 'yandex', '--no-output'])
            return run_rclone(config, ['config', 'create', 'ya', 'local', '--no-output'])

        def trial():
            engine = load()
            engine.opened = lambda: False
            return engine

        with (patch.object(access, 'run_rclone', side_effect=local_config),
              patch.object(cli, 'load_trial', side_effect=trial),
              patch.object(cli, 'control') as control, patch.object(cli, 'notify')):
            self.assertEqual(cli.setup(), 'ok')
            control.assert_called_once_with('enable', '--now', *cli.UNITS)
        self.assertEqual(self.calls.count('GetSecret'), 1)
        self.assertEqual(self.calls.count('CreateItem'), 2)
        check_config(access.ACCOUNT)
        profile = profiles.current()
        folder, name = profile['remote'].split('/')
        items = profiles.browse(profiles.DEFAULT, folder)['items']
        self.assertEqual(items, [dict(name=name, folder=False)])
        with keyring_session() as keys:
            trial_pass = keys.read(dict(DEMO_KEY, trial=profile['trial']))
            self.assertTrue(trial_pass != keys.password())
            self.assertIn(b'Demo', keepass(trial_pass, 'ls', '-q', profile['local']))
        self.assertEqual(read_vault(Path(profile['local'])), read_vault(self.home / profile['remote']))

    def offline_and_timeout(self):
        with keyring_session() as keys, self.assertRaisesRegex(Problem, 'keyring_unavailable'):
            keys.password()
        self.assertFalse(self.running())
        # A deliberately unresponsive Secret Service, with no real daemon.
        xml = f'''<node><interface name="{SERVICE}">
         <method name="SearchItems"><arg type="a{{ss}}" direction="in"/>
         <arg type="ao" direction="out"/><arg type="ao" direction="out"/></method>
         </interface></node>'''
        info = self.Gio.DBusNodeInfo.new_for_xml(xml)
        requests = []
        def hang(*args):
            requests.append(args[-1])
        ident = self.bus.register_object(ROOT, info.interfaces[0], hang, None, None)
        self.addCleanup(self.bus.unregister_object, ident)
        self.call('RequestName', (BUS, 0), '(su)')
        loop = self.GLib.MainLoop()
        thread = threading.Thread(target=loop.run, daemon=True)
        thread.start()
        try:
            before = time.monotonic()
            with patch('vaultsync.keyring.TIMEOUT', 1):
                with keyring_session() as keys, self.assertRaisesRegex(Problem, 'keyring_unavailable'):
                    keys.password()
            self.assertLess(time.monotonic() - before, 3)
            self.assertEqual(len(requests), 1)
        finally:
            loop.quit()
            thread.join(timeout=2)

    def lookup_and_relock(self):
        self.provision()
        demo = dict(DEMO_KEY, trial=secrets.token_hex(8))
        sample = secrets.token_urlsafe(24).encode()
        with keyring_session() as keys:
            keys.create(demo, 'Trial', sample)
            self.assertTrue(keys.read(demo) == sample)
        self.calls.clear()
        self.destinations.clear()
        with keyring_session() as keys:
            for _ in range(18):
                self.assertTrue(keys.password() == self.key)
            self.assertEqual(self.calls.count('SearchItems'), 1)
            self.assertEqual(self.calls.count('OpenSession'), 1)
            self.assertEqual(self.calls.count('GetSecret'), 1)
            self.assertEqual(self.destinations, [keys.owner] * 3)
            collection = keys.path.rpartition('/')[0]
            self.call('Lock', ([collection],), '(ao)', BUS)
            self.wait_for(lambda: keys.failure)
            with self.assertRaisesRegex(Problem, 'keyring_locked'):
                keys.password()
            self.assertFalse(any(keys.key))
        with keyring_session() as keys, self.assertRaisesRegex(Problem, 'keyring_locked'):
            keys.password()
        self.assertEqual(self.calls.count('GetSecret'), 1)

    def legacy_key_and_lost_connection(self):
        self.start()
        # Equivalent to the old secret-tool store, without a schema name.
        _, _, Secret = libraries()
        value = Secret.Value.new(self.key.decode(), len(self.key), 'text/plain')
        self.assertTrue(Secret.password_store_binary_sync(None, KEY, None, 'Test', value, None))
        # GIO shares one connection within a process. Losing the bus is
        # terminal for that worker. The next oneshot starts a new process.
        worker = """
from vaultsync.keyring import keyring_session, Problem
with keyring_session() as session:
    session.password()
    session.bus.close_sync(None)
    try:
        session.password()
    except Problem as err:
        if str(err) == 'keyring_unavailable':
            raise SystemExit(0)
    raise SystemExit(1)
"""
        result = subprocess.run([sys.executable, '-B', '-c', worker],
                                cwd=Path(__file__).resolve().parents[1], timeout=10,
                                capture_output=True)
        self.assertEqual(result.returncode, 0)
        with keyring_session() as fresh:
            self.assertTrue(fresh.password() == self.key)

    def replaced_during_connect(self):
        self.provision()
        _, _, Secret = libraries()
        original = Secret.Service.open_sync

        def replace_owner(*args):
            self.stop()
            self.start()
            return original(*args)

        with patch.object(Secret.Service, 'open_sync', side_effect=replace_owner) as opening:
            with keyring_session() as keys, self.assertRaisesRegex(Problem, 'keyring_unavailable'):
                keys.password()
            opening.assert_called_once()
        self.assertNotIn('SearchItems', self.calls)
        self.assertNotIn('GetSecret', self.calls)
        with keyring_session() as fresh:
            self.assertTrue(fresh.password() == self.key)
        self.assertEqual(self.calls.count('GetSecret'), 1)

    def removed_while_connected(self):
        self.provision()
        with keyring_session() as keys:
            self.assertTrue(keys.password() == self.key)
            prompt, = self.bus.call_sync(keys.owner, keys.path, 'org.freedesktop.Secret.Item',
                                         'Delete', None, self.GLib.VariantType.new('(o)'),
                                         self.Gio.DBusCallFlags.NO_AUTO_START, 2000, None).unpack()
            self.assertEqual(prompt, '/')
            self.wait_for(lambda: keys.failure)
            self.assertFalse(any(keys.key))
            with self.assertRaisesRegex(Problem, 'keyring_missing'):
                keys.password()
        self.assertEqual(self.calls.count('GetSecret'), 1)

    def competing_writer(self):
        self.interrupt('capture', competitor=True)

    def during_read(self):
        self.interrupt('cat')

    def after_staging(self):
        self.interrupt('rcat')

    def after_capture(self):
        self.interrupt('capture')

    def after_publication(self):
        self.interrupt('publish')

    def interrupt(self, boundary, competitor=False):
        self.provision()
        config = self.home / 'test.conf'
        config.touch(mode=0o600)
        with keyring_session():
            for args in (['config', 'encryption', 'set'],
                         ['config', 'create', 'ya', 'local', '--no-output']):
                self.assertEqual(run_rclone(config, args).returncode, 0)
        check_config(config)
        self.assertNotIn(b'type = local', config.read_bytes())
        local = self.home / 'test.kdbx'
        password = secrets.token_urlsafe(24).encode()
        keepass(password, 'db-create', '-q', '-p', '-t', '100', local, repeat=2)
        before = read_vault(local)
        cloud = self.home / 'Cloud.kdbx'
        atomic(cloud, before)
        disk = Disk(cloud.name, config)
        disk.require_yandex = lambda: None  # Real local rclone backend, no cloud account.
        engine = Sync(self.home / 'state', local, disk, opened=lambda: False)
        self.assertEqual(engine.run('init'), 'ok')
        history = read_json(engine.history)
        keepass(password, 'add', '-q', '-g', cloud if boundary == 'cat' else local, 'test')
        after = read_vault(cloud if boundary == 'cat' else local)
        original = subprocess.run
        interrupted = False

        def run(cmd, **kwargs):
            nonlocal interrupted
            self.assertFalse(interrupted, 'rclone retried after access loss')
            result = original(cmd, **kwargs)
            if 'operations/movefile' in cmd:
                op = 'publish' if 'dstRemote=' + disk.remote in cmd else 'capture'
            else:
                op = 'rcat' if 'rcat' in cmd else 'cat' if 'cat' in cmd else None
            if op == boundary:
                self.assertEqual(result.returncode, 0)
                interrupted = True
                # The server may already have committed the command. Lose the
                # provider before the worker handles rclone's successful reply.
                with keyring_session() as keys:
                    self.stop()
                    self.start(locked=True)
                    self.wait_for(lambda: keys.failure)
            return result

        self.calls.clear()
        with patch('vaultsync.access.subprocess.run', side_effect=run):
            self.assertEqual(engine.run(), 'keyring_unavailable')
        self.assertTrue(interrupted)
        self.assertEqual(self.calls.count('GetSecret'), 1)
        self.assertEqual(read_json(engine.history), history)
        self.assertEqual(read_vault(local), before if boundary == 'cat' else after)
        self.assertEqual(engine.archive.upload.exists(), boundary != 'cat')
        if boundary != 'cat':
            self.assertTrue(any(read_vault(f) == before for f in
                                (engine.root / 'backups').glob('*.kdbx')))
        if boundary == 'capture':
            self.assertFalse(cloud.exists())
        if boundary == 'publish':
            self.assertEqual(read_vault(cloud), after)
        engine.request_retry()
        with patch('vaultsync.access.subprocess.run', side_effect=AssertionError('locked')):
            self.assertEqual(engine.run(), 'keyring_locked')
        self.assertEqual(engine.archive.upload.exists(), boundary != 'cat')
        self.assertEqual(read_json(engine.history), history)
        if competitor:
            atomic(cloud, before)
            keepass(password, 'add', '-q', '-g', cloud, 'other')
            rival = read_vault(cloud)
        self.stop()
        self.start()
        self.calls.clear()
        self.assertEqual(engine.run(), 'keyring_locked')
        self.assertFalse(self.calls)
        if competitor:
            with patch('vaultsync.retry.time.time', return_value=engine.retry.waiting()['retry_at']):
                self.assertEqual(engine.run(), 'conflict')
            self.assertEqual(read_vault(local), after)
            self.assertEqual(read_vault(cloud), rival)
            pair = engine.root / 'conflicts' / engine.h.pair
            self.assertEqual(read_vault(pair / 'disk.kdbx'), rival)
            self.assertEqual(read_vault(pair / 'local.kdbx'), after)
            self.assertFalse(engine.archive.upload.exists())
            self.assertEqual(read_json(engine.history)['base'], digest(before))
            return
        engine.request_retry()
        with patch.object(disk, 'stage', wraps=disk.stage) as stage:
            self.assertEqual(engine.run(), 'ok')
            if boundary == 'publish':
                stage.assert_not_called()
        self.assertEqual(self.calls.count('GetSecret'), 1)
        self.assertEqual(read_vault(local), after)
        self.assertEqual(read_vault(cloud), after)
        self.assertFalse(engine.archive.upload.exists())
        self.assertFalse(engine.retry.path.exists())
        self.assertFalse(list(self.home.glob('.omarchy-*')))
        self.assertEqual(read_json(engine.history)['base'], digest(after))
        for f in self.home.rglob('*'):
            if f.is_file() and not f.is_symlink():
                self.assertFalse(any(v in f.read_bytes() for v in (self.key, self.master, password)),
                                 'plaintext credential in private fixture')


if __name__ == '__main__':
    unittest.main()
