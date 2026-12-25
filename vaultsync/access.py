"""Dedicated rclone profile. Neither the OAuth token nor its key travel in argv."""
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile

HOME = Path.home()
APP = 'yadisk-omarchy'
CONFIG = HOME / '.config' / APP
STATE = HOME / '.local/state' / APP
DATA = HOME / '.local/share' / APP
BIN = HOME / '.local/bin' / APP
RCLONE = Path('/usr/bin/rclone')
if not RCLONE.exists():
    RCLONE = HOME / '.local/bin/rclone'
ACCOUNT = CONFIG / 'rclone.conf'
KEY = ['service', APP, 'profile', 'disk-v1']
LOOKUP = '/usr/bin/secret-tool lookup ' + ' '.join(KEY)
ENCRYPTED = b'# Encrypted rclone configuration File\n\nRCLONE_ENCRYPT_V0:\n'


class Problem(Exception):
    """Only fixed status keys are safe to publish."""


def private(folder):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = folder.lstat()
    if (folder.resolve() != folder or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise Problem('unsafe')
    return folder


def protected(path):
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise Problem('unsafe')


def check_keyring():
    # Avoid unlocking the collection in a recurring background job.
    try:
        r = subprocess.run(['/usr/bin/busctl', '--user', 'get-property',
                            'org.freedesktop.secrets', '/org/freedesktop/secrets/aliases/default',
                            'org.freedesktop.Secret.Collection', 'Locked'],
                           capture_output=True, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        raise Problem('auth') from None
    if r.returncode or r.stdout.strip() != b'b false':
        raise Problem('auth')


def check_config(path):
    protected(path)
    with path.open('rb') as f:
        if f.read(len(ENCRYPTED)) != ENCRYPTED:
            raise Problem('auth')


def run_rclone(config, args, *, data=b'', timeout=85, lookup=LOOKUP, browser_dir=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('RCLONE_')}
    if browser_dir:
        env['PATH'] = str(browser_dir) + os.pathsep + env.get('PATH', os.defpath)
    cmd = [RCLONE, '--config', config, '--password-command', lookup,
           '--ask-password=false', '--retries=1', '--low-level-retries=1',
           '--contimeout=10s', '--timeout=30s', '--log-level=ERROR', *args]
    try:
        return subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise Problem('offline') from None


def authorize(config=ACCOUNT):
    """Give every new login its own encrypted config, never rebind a live profile."""
    private(CONFIG)
    private(config.parent)
    check_keyring()
    if os.path.lexists(config):
        raise Problem('unsafe')
    # Never replace the key of an existing profile if its config was moved.
    args = ['/usr/bin/secret-tool']
    if subprocess.run([*args, 'lookup', *KEY], capture_output=True, timeout=10).returncode:
        if ACCOUNT.exists() or any((CONFIG / 'accounts').glob('*.conf')):
            raise Problem('auth')
        subprocess.run([*args, 'store', '--label=Omarchy · Yandex Disk', *KEY],
                       input=secrets.token_urlsafe(48).encode(),
                       capture_output=True, check=True, timeout=45)
    with tempfile.TemporaryDirectory(dir=CONFIG) as d:
        tmp = Path(d) / 'account.conf'
        tmp.touch(mode=0o600)
        if run_rclone(tmp, ['config', 'encryption', 'set']).returncode:
            raise Problem('auth')
        check_config(tmp)
        # Avoid reusing the regular browser's current login for a new connection.
        browser = Path(d) / 'xdg-open'
        browser.write_text('''#!/bin/sh
case "$1" in
  http://127.0.0.1:*/auth*|http://localhost:*/auth*)
    exec /usr/bin/omarchy-launch-browser --private "$1" ;;
  *) exit 1 ;;
esac
''')
        browser.chmod(0o700)
        result = run_rclone(tmp, ['config', 'create', 'ya', 'yandex', '--no-output'],
                            timeout=420, browser_dir=Path(d))
        if result.returncode:
            raise Problem('auth')
        check_config(tmp)
        os.link(tmp, config)
