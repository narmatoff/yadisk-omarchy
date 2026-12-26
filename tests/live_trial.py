"""Opt-in, single-use acceptance run. Only the freshly created trial profile is accepted."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from vaultsync.access import DATA, STATE
from vaultsync.disk import Disk
from vaultsync.files import atomic, read_json, read_vault
from vaultsync.sync import Sync, editor_open
from vaultsync.trial import DEMO_KEY, PROFILE, keepass


def require(valid):
    if not valid:
        raise RuntimeError('Trial stopped. Recheck the demo profile and preserved copies.')


def run():
    os.umask(0o077)
    p = read_json(PROFILE)
    token = p['trial']
    require(re.fullmatch('[a-f0-9]{16}', token))
    folder = 'Omarchy-KeePassXC-test-' + token
    local = DATA / 'vault' / 'Demo.kdbx'
    require(p['local'] == str(local) and p['remote'] == folder + '/Учебная база.kdbx')
    require(not editor_open())
    seed = DATA / 'trials' / token / 'initial.kdbx'
    password = subprocess.run(['/usr/bin/secret-tool', 'lookup', *DEMO_KEY, 'trial', token],
                              check=True, capture_output=True, timeout=10).stdout.strip()
    require(password and read_vault(local) == read_vault(seed))
    disk = Disk(p['remote'])
    engine = Sync(STATE, local, disk)

    def check_control():
        payload = disk.run(['cat', 'ya:' + folder, '--no-traverse', '--files-from-raw', '-',
                            '--count', '64'], b'control.txt\n')
        require(payload == seed.with_name('control.txt').read_bytes())

    def step(command, expected):
        t = time.monotonic()
        actual = engine.run(command)
        print(command, actual, round(time.monotonic()-t, 1), flush=True)
        require(actual == expected)

    def add(path, name):
        keepass(password, 'add', '-q', '-g', path, name)

    def edit_other(path, name):
        before = read_vault(path)
        add(path, name)
        engine.archive.snapshot(before)
        disk.write(read_vault(path), expected=before, archive=engine.archive)

    check_control()
    require(disk.read() == read_vault(seed))
    with tempfile.TemporaryDirectory(dir=seed.parent) as d:
        other = Path(d) / 'Other.kdbx'
        add(local, 'Laptop')
        step('sync', 'ok')
        atomic(other, disk.read())
        require(keepass(password, 'ls', '-q', other).splitlines().count(b'Laptop') == 1)
        print('upload verified', flush=True)
        edit_other(other, 'Phone')
        engine.opened = lambda: True
        before = read_vault(local)
        step('sync', 'waiting')
        require(before == read_vault(local) and read_vault(engine.archive.pending) == read_vault(other))
        engine.opened = editor_open
        step('sync', 'ok')
        require(read_vault(local) == read_vault(other))
        print('download verified', flush=True)
        add(local, 'LocalEdit')
        edit_other(other, 'CloudEdit')
        step('sync', 'conflict')
        step('resume', 'conflict')
        pair = STATE / 'conflicts' / engine.h.pair
        require(read_vault(pair / 'disk.kdbx') == read_vault(other))
        require(read_vault(pair / 'local.kdbx') == read_vault(local))
        keepass(password, 'merge', '-q', '-s', local, pair / 'disk.kdbx')
        step('merge', 'ok')
        atomic(other, disk.read())
        require(read_vault(other) == read_vault(local))
        entries = set(keepass(password, 'ls', '-q', other).splitlines())
        require({b'Demo', b'Laptop', b'Phone', b'CloudEdit', b'LocalEdit'} <= entries)
        print('conflict and merge verified', flush=True)
        step('pause', 'paused')
        restored = seed.parent / 'Restored.kdbx'
        backup = sorted((STATE / 'backups').glob('*.kdbx'))[-1]
        engine.archive.restore(backup, restored)
        require(b'CloudEdit' in keepass(password, 'ls', '-q', restored).splitlines())
        print('restore to new file verified', flush=True)
        step('resume', 'ok')
        check_control()
        print('control unchanged', flush=True)


if __name__ == '__main__':
    run()
