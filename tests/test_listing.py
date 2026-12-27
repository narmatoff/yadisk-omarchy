"""Exercise real child pipes without a network, keyring, or user profile."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from vaultsync import profiles
from vaultsync.access import Problem, bounded_output, run_rclone
from vaultsync.disk import Disk


class ListingLimits(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('vaultsync.keyring.KeyringSession.read',
                                side_effect=lambda attrs: bytearray(b'synthetic')))

    def run_child(self, script, limit=4096, timeout=3):
        return bounded_output([sys.executable, '-I', '-c', script], os.environ, timeout, limit)

    def test_exact_limit_and_stderr_do_not_deadlock(self):
        p = self.run_child("import os; os.write(2,b'e'*65536); os.write(1,b'x'*4096)")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, b'x' * 4096)
        self.assertEqual(p.stderr, b'e' * 65536)

    def test_one_extra_byte_stops_and_reaps_child_before_eof(self):
        with tempfile.TemporaryDirectory() as folder:
            pid = Path(folder) / 'pid'
            script = (f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); "
                      "os.write(1,b'x'*4097); time.sleep(30)")
            with self.assertRaisesRegex(Problem, '^too_many$'):
                self.run_child(script)
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(pid.read_text()), os.WNOHANG)

    def test_excess_stderr_aborts(self):
        with self.assertRaisesRegex(Problem, '^io$'):
            self.run_child("import os,time; os.write(2,b'e'*65537); time.sleep(30)")

    def test_deadline_with_open_or_closed_pipes(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder) / 'fake'
            for close in ('', 'os.close(1); os.close(2); '):
                child.write_text(f'#!{sys.executable}\nimport time,os\n{close}time.sleep(30)\n')
                child.chmod(0o700)
                with patch('vaultsync.access.RCLONE', child), self.assertRaisesRegex(Problem, '^offline$'):
                    run_rclone('unused', ['lsjson'], stdout_limit=100, timeout=0.2)

    def test_browse_rejects_oversize_before_decoding(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder) / 'fake'
            child.write_text(f'#!{sys.executable}\nimport os,time\n'
                             'for _ in range(256): os.write(1,b"x"*65536)\n'
                             'os.write(1,b"!"); time.sleep(30)\n')
            child.chmod(0o700)
            with (patch('vaultsync.access.RCLONE', child),
                  patch('vaultsync.disk.check_config'), patch.object(profiles, 'ACCOUNT', child),
                  patch('vaultsync.profiles.json.loads', side_effect=AssertionError('unbounded parse')),
                  self.assertRaisesRegex(Problem, '^too_many$')):
                profiles.browse('default', '')

    def test_bounded_auth_error_still_classified(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder) / 'fake'
            child.write_text('#!/bin/sh\necho "401 Unauthorized" >&2\nexit 1\n')
            child.chmod(0o700)
            with (patch('vaultsync.access.RCLONE', child), patch('vaultsync.disk.check_config'),
                  self.assertRaisesRegex(Problem, '^auth$')):
                Disk('Demo.kdbx', child).run(['lsjson'], stdout_limit=1024)
