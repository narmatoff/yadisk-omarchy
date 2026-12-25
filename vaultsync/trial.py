"""Only explicit trial creation uses KeePassXC CLI or creates any cloud file."""
import os
from pathlib import Path
import secrets
import subprocess
from uuid import uuid4

from .access import APP, CONFIG, DATA, Problem, private
from .disk import Disk
from .files import read_vault, write_json

PROFILE = CONFIG / 'profile.json'
DEMO_KEY = ['service', APP, 'purpose', 'demo-only']


def keepass(password, *args, repeat=1):
    result = subprocess.run(['/usr/bin/keepassxc-cli', *args],
                            input=(password+b'\n')*repeat, capture_output=True, timeout=60)
    if result.returncode:
        raise Problem('demo_error')
    return result.stdout


def create_trial():
    if os.path.lexists(PROFILE):
        raise Problem('unsafe')
    private(CONFIG)
    private(DATA)
    token = uuid4().hex[:16]
    folder = 'Omarchy-KeePassXC-test-' + token
    remote = folder + '/Учебная база.kdbx'
    disk = Disk(remote)
    if disk.run(['lsjson', '--stat', 'ya:' + folder], allow_missing=True) is not None:
        raise Problem('unsafe')
    seed = private(DATA / 'trials' / token) / 'initial.kdbx'
    password = secrets.token_urlsafe(24).encode()
    subprocess.run(['/usr/bin/secret-tool', 'store', '--label=Omarchy · KeePassXC Demo',
                    *DEMO_KEY, 'trial', token],
                   input=password, check=True, timeout=30, capture_output=True)
    keepass(password, 'db-create', '-q', '-p', '-t', '100', seed, repeat=2)
    keepass(password, 'add', '-q', '-g', seed, 'Demo')
    control = seed.with_name('control.txt')
    control.write_bytes(secrets.token_hex(16).encode())
    control.chmod(0o600)
    for src, name in [(control, 'control.txt'), (seed, Path(remote).name)]:
        disk.run(['copyto', '--immutable', '--no-traverse', src, 'ya:' + folder + '/' + name])
    if disk.read() != read_vault(seed):
        raise Problem('changed')
    local = private(DATA / 'vault') / 'Demo.kdbx'
    if os.path.lexists(local):
        raise Problem('unsafe')
    write_json(PROFILE, dict(remote=remote, local=str(local), trial=token))
    return token
