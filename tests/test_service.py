"""Run each native test with a fresh bus, no service activation and an empty home."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from vaultsync.access import RCLONE


class PrivateService(unittest.TestCase):
    def exercise(self, case):
        with tempfile.TemporaryDirectory(dir='/tmp') as d:
            home = Path(d)
            bindir = home / '.local/bin'
            bindir.mkdir(parents=True)
            (bindir / 'rclone').symlink_to(RCLONE)
            bus = home / 'bus.conf'
            bus.write_text(f'''<busconfig>
              <type>session</type><listen>unix:path={home}/bus</listen>
              <auth>EXTERNAL</auth>
              <policy context="default">
                <allow send_destination="*"/><allow receive_sender="*"/><allow own="*"/>
              </policy>
            </busconfig>''')
            env = dict(PATH='/usr/bin', LANG='C.UTF-8', HOME=d, XDG_RUNTIME_DIR=d,
                       XDG_CONFIG_HOME=d + '/config', XDG_DATA_HOME=d + '/data',
                       XDG_CACHE_HOME=d + '/cache', TMPDIR=d)
            script = Path(__file__).resolve().with_name('private_service.py')
            with subprocess.Popen(['dbus-run-session', '--config-file', bus, '--',
                                   sys.executable, '-IB', script, 'Service.' + case],
                                  env=env, cwd=d, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True) as child:
                try:
                    _, err = child.communicate(timeout=45)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.communicate()
                    self.fail('Private service test timed out')
                if child.returncode:
                    self.fail(err.decode(errors='replace')[-3000:])

    def test_new_profile_trial_and_browse(self):
        self.exercise('new_profile_trial_and_browse')

    def test_service_offline_and_timeout(self):
        self.exercise('offline_and_timeout')

    def test_noninteractive_lookup_and_relock(self):
        self.exercise('lookup_and_relock')

    def test_legacy_key_and_lost_connection(self):
        self.exercise('legacy_key_and_lost_connection')

    def test_owner_replaced_during_connection(self):
        self.exercise('replaced_during_connect')

    def test_connection_key_deleted(self):
        self.exercise('removed_while_connected')

    def test_competing_writer_while_locked(self):
        self.exercise('competing_writer')

    def test_daemon_loss_during_read(self):
        self.exercise('during_read')

    def test_daemon_loss_after_staging(self):
        self.exercise('after_staging')

    def test_daemon_loss_after_capture(self):
        self.exercise('after_capture')

    def test_daemon_loss_after_publication(self):
        self.exercise('after_publication')
